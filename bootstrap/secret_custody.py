"""Local Git and SOPS/age custody for Compose-first bootstrap.

Secret-bearing command output is kept in memory only long enough to write a
permission-restricted destination.  Reports contain paths and counts, never
secret material or command diagnostics.
"""

from __future__ import annotations

from dataclasses import dataclass
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import stat
import subprocess
import sys
from typing import Any, Protocol, TextIO


@dataclass(frozen=True)
class Layout:
    repo: Path
    identity: Path
    runtime: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "repo", Path(self.repo))
        object.__setattr__(self, "identity", Path(self.identity))
        object.__setattr__(self, "runtime", Path(self.runtime))


@dataclass(frozen=True)
class OperationReport:
    operation: str
    status: str
    files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "files": list(self.files),
            "operation": self.operation,
            "status": self.status,
        }


class Runner(Protocol):
    def generate_identity(self) -> tuple[str, str]: ...

    def recipient_for_identity(self, identity: str) -> str: ...

    def encrypt(self, plaintext: bytes, recipient: str) -> bytes: ...

    def decrypt(self, ciphertext: bytes, identity_path: Path) -> bytes: ...


class SopsRunner:
    """Run only the four age/SOPS operations needed by custody."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 10.0,
        max_output: int = 4 * 1024 * 1024,
        sops_path: str = "sops",
        age_keygen_path: str = "age-keygen",
    ) -> None:
        if timeout_seconds <= 0 or max_output <= 0:
            raise ValueError("runner limits must be positive")
        self.timeout_seconds = timeout_seconds
        self.max_output = max_output
        self.sops_path = sops_path
        self.age_keygen_path = age_keygen_path

    def _run(
        self,
        operation: str,
        argv: tuple[str, ...],
        input_bytes: bytes | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> bytes:
        environment = {
            "HOME": "/nonexistent",
            "LANG": "C",
            "LC_ALL": "C",
            "PATH": "/usr/local/bin:/usr/bin:/bin",
        }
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
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"{operation} failed") from error
        if completed.returncode != 0 or len(completed.stdout) > self.max_output:
            raise RuntimeError(f"{operation} failed")
        return completed.stdout

    def generate_identity(self) -> tuple[str, str]:
        raw = self._run("identity generation", (self.age_keygen_path,))
        if len(raw) > 64 * 1024:
            raise RuntimeError("identity generation failed")
        try:
            identity = raw.decode("utf-8").strip()
        except UnicodeDecodeError as error:
            raise RuntimeError("identity generation failed") from error
        recipient = self.recipient_for_identity(identity)
        return identity, recipient

    def recipient_for_identity(self, identity: str) -> str:
        output = self._run(
            "recipient derivation", (self.age_keygen_path, "-y"), identity.encode("utf-8")
        )
        try:
            recipient = output.decode("utf-8").strip()
        except UnicodeDecodeError as error:
            raise RuntimeError("recipient derivation failed") from error
        if not recipient.startswith("age1") or any(character.isspace() for character in recipient):
            raise RuntimeError("recipient derivation failed")
        return recipient

    def encrypt(self, plaintext: bytes, recipient: str) -> bytes:
        return self._run(
            "encrypt",
            (
                self.sops_path, "--encrypt", "--age", recipient,
                "--input-type", "json", "--output-type", "json", "/dev/stdin",
            ),
            plaintext,
        )

    def decrypt(self, ciphertext: bytes, identity_path: Path) -> bytes:
        return self._run(
            "decrypt",
            (
                self.sops_path, "--decrypt", "--input-type", "json",
                "--output-type", "json", "/dev/stdin",
            ),
            ciphertext,
            {"SOPS_AGE_KEY_FILE": str(identity_path)},
        )


def _validate_recipient(recipient: str) -> str:
    if not isinstance(recipient, str) or re.fullmatch(r"age1[0-9a-z]{8,4096}", recipient) is None:
        raise ValueError("age recipient is invalid")
    return recipient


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


def _open_identity_parent(identity_path: Path, *, create: bool = False) -> int:
    try:
        descriptor = _open_absolute_directory(identity_path.parent, create=create)
    except (OSError, ValueError) as error:
        raise ValueError("identity parent must be a regular directory") from error
    metadata = os.fstat(descriptor)
    if metadata.st_mode & 0o777 != 0o700:
        os.close(descriptor)
        raise ValueError("identity parent permissions must be 0700")
    return descriptor


def _validated_identity(identity_path: Path) -> str:
    parent = _open_identity_parent(identity_path)
    try:
        try:
            descriptor = os.open(
                identity_path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent,
            )
        except OSError as error:
            raise ValueError("identity must be a regular file") from error
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("identity must be a regular file")
            if metadata.st_mode & 0o777 != 0o600:
                raise ValueError("identity permissions must be 0600")
            if metadata.st_nlink != 1:
                raise ValueError("identity must not have hardlinks")
            raw = bytearray()
            while len(raw) <= 64 * 1024:
                chunk = os.read(descriptor, 8192)
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > 64 * 1024:
                raise ValueError("identity exceeds size limit")
            return bytes(raw).decode("utf-8")
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)


def _recipient(layout: Layout, runner: Runner) -> str:
    identity = _validated_identity(layout.identity)
    return _validate_recipient(runner.recipient_for_identity(identity))


def _read_bounded_regular_file_at(parent: int, name: str, limit: int, label: str) -> bytes:
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent,
        )
    except OSError as error:
        raise ValueError(f"{label} must be a regular file") from error
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"{label} must be a regular file")
        if metadata.st_size > limit:
            raise ValueError(f"{label} exceeds size limit")
        value = bytearray()
        while len(value) <= limit:
            chunk = os.read(descriptor, min(64 * 1024, limit + 1 - len(value)))
            if not chunk:
                break
            value.extend(chunk)
        if len(value) > limit:
            raise ValueError(f"{label} exceeds size limit")
        return bytes(value)
    finally:
        os.close(descriptor)


def _validate_runtime_boundary(runtime: Path) -> None:
    absolute = Path(os.path.abspath(runtime))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("runtime path components must be regular directories")
    if absolute.exists():
        generations = absolute / "generations"
        try:
            metadata = generations.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("runtime generations must be a regular directory")


def _open_or_create_directory(path: Path, mode: int) -> int:
    absolute = Path(os.path.abspath(path))
    descriptor = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in absolute.parts[1:]:
            try:
                os.mkdir(part, mode, dir_fd=descriptor)
            except FileExistsError:
                pass
            child = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=descriptor,
            )
            os.close(descriptor)
            descriptor = child
        os.fchmod(descriptor, mode)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _open_or_create_child(parent: int, name: str, mode: int) -> int:
    try:
        os.mkdir(name, mode, dir_fd=parent)
    except FileExistsError:
        pass
    descriptor = os.open(
        name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        dir_fd=parent,
    )
    os.fchmod(descriptor, mode)
    return descriptor


def _descriptor_is_within(child: int, ancestor: int) -> bool:
    ancestor_metadata = os.fstat(ancestor)
    ancestor_identity = (ancestor_metadata.st_dev, ancestor_metadata.st_ino)
    current = os.dup(child)
    try:
        while True:
            current_metadata = os.fstat(current)
            current_identity = (current_metadata.st_dev, current_metadata.st_ino)
            if current_identity == ancestor_identity:
                return True
            parent = os.open(
                "..",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=current,
            )
            parent_metadata = os.fstat(parent)
            parent_identity = (parent_metadata.st_dev, parent_metadata.st_ino)
            if parent_identity == current_identity:
                os.close(parent)
                return False
            os.close(current)
            current = parent
    finally:
        os.close(current)


def _open_repository_secrets(repo: Path) -> tuple[int, int]:
    repository = _open_absolute_directory(repo, create=False)
    try:
        secrets_descriptor = os.open(
            "secrets",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=repository,
        )
    except OSError as error:
        os.close(repository)
        raise ValueError("secrets must be a regular directory") from error
    return repository, secrets_descriptor


def _atomic_write_at(parent: int, name: str, content: bytes, mode: int, prefix: str) -> None:
    temporary = f"{prefix}{secrets.token_hex(12)}"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        mode,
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


def _parse_document(plaintext: bytes) -> dict[str, Any]:
    if len(plaintext) > 2 * 1024 * 1024:
        raise ValueError("document exceeds size limit")

    def exact_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("document contains a duplicate field")
            result[key] = value
        return result

    try:
        value = json.loads(plaintext, object_pairs_hook=exact_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("document must be valid UTF-8 JSON") from error
    if not isinstance(value, dict) or set(value) != {"schema_version", "files"}:
        raise ValueError("document must contain only schema_version and files")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("document must use schema_version 1")
    files = value["files"]
    if not isinstance(files, list) or not files or len(files) > 256:
        raise ValueError("document files must be a non-empty bounded array")
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "content"}:
            raise ValueError("each file must contain only path and content")
        path, content = item["path"], item["content"]
        if not isinstance(path, str) or not isinstance(content, str):
            raise ValueError("file path and content must be strings")
        candidate = PurePosixPath(path)
        if (
            not path
            or len(path.encode("utf-8")) > 255
            or "\\" in path
            or candidate.is_absolute()
            or any(part in ("", ".", "..") for part in candidate.parts)
            or path != candidate.as_posix()
        ):
            raise ValueError("file path must be normalized and relative")
        if path in seen:
            raise ValueError("document contains duplicate file paths")
        if not content or len(content.encode("utf-8")) > 1024 * 1024:
            raise ValueError("file content exceeds size limit")
        seen.add(path)
    return value


def _encrypted_recipients(ciphertext: bytes) -> list[str]:
    try:
        encrypted = json.loads(ciphertext)
        age_entries = encrypted["sops"]["age"]
        recipients = [item["recipient"] for item in age_entries]
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
    ) as error:
        raise ValueError("encrypted document is malformed") from error
    if not recipients or any(not isinstance(item, str) for item in recipients):
        raise ValueError("encrypted document is malformed")
    return recipients


def seal_document(
    layout: Layout, runner: Runner, name: str, plaintext: bytes
) -> OperationReport:
    if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name) is None:
        raise ValueError("document name is invalid")
    _parse_document(plaintext)
    recipient = _recipient(layout, runner)
    ciphertext = runner.encrypt(plaintext, recipient)
    if _encrypted_recipients(ciphertext) != [recipient]:
        raise ValueError("encrypted document does not contain exactly the host recipient")
    destination_name = f"{name}.sops.json"
    repository_descriptor, secrets_descriptor = _open_repository_secrets(layout.repo)
    try:
        _atomic_write_at(
            secrets_descriptor, destination_name, ciphertext, 0o600, ".seal-"
        )
    finally:
        os.close(secrets_descriptor)
        os.close(repository_descriptor)
    return OperationReport("seal", "ok", (f"secrets/{destination_name}",))


def project_document(layout: Layout, runner: Runner, name: str) -> OperationReport:
    if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name) is None:
        raise ValueError("document name is invalid")
    repository = Path(os.path.abspath(layout.repo))
    runtime = Path(os.path.abspath(layout.runtime))
    if runtime.is_relative_to(repository):
        raise ValueError("runtime plaintext must remain outside repository")
    repository_descriptor, secrets_descriptor = _open_repository_secrets(layout.repo)
    try:
        ciphertext = _read_bounded_regular_file_at(
            secrets_descriptor,
            f"{name}.sops.json",
            4 * 1024 * 1024,
            "encrypted document",
        )
    finally:
        os.close(secrets_descriptor)
        os.close(repository_descriptor)
    recipient = _recipient(layout, runner)
    if _encrypted_recipients(ciphertext) != [recipient]:
        raise ValueError("encrypted document does not contain exactly the host recipient")
    _validate_runtime_boundary(layout.runtime)
    repository_boundary_descriptor = _open_absolute_directory(layout.repo, create=False)
    runtime_descriptor: int | None = None
    generations_descriptor: int | None = None
    generation_descriptor: int | None = None
    try:
        runtime_descriptor = _open_or_create_directory(layout.runtime, 0o700)
        if _descriptor_is_within(runtime_descriptor, repository_boundary_descriptor):
            raise ValueError("runtime plaintext must remain outside repository")
        plaintext = runner.decrypt(ciphertext, layout.identity)
        document = _parse_document(plaintext)
        if _descriptor_is_within(runtime_descriptor, repository_boundary_descriptor):
            raise ValueError("runtime plaintext must remain outside repository")

        generations_descriptor = _open_or_create_child(
            runtime_descriptor, "generations", 0o700
        )
        generation_name = secrets.token_hex(12)
        os.mkdir(generation_name, 0o700, dir_fd=generations_descriptor)
        generation_descriptor = os.open(
            generation_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=generations_descriptor,
        )
        generation = layout.runtime / "generations" / generation_name
        temporary_link: str | None = None
        try:
            projected: list[str] = []
            for item in document["files"]:
                parts = PurePosixPath(item["path"]).parts
                parent_descriptor = os.dup(generation_descriptor)
                try:
                    for part in parts[:-1]:
                        child = _open_or_create_child(parent_descriptor, part, 0o700)
                        os.close(parent_descriptor)
                        parent_descriptor = child
                    descriptor = os.open(
                        parts[-1],
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=parent_descriptor,
                    )
                    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                        stream.write(item["content"])
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.fsync(parent_descriptor)
                finally:
                    os.close(parent_descriptor)
                projected.append(item["path"])
            os.fsync(generation_descriptor)
            temporary_link = f".current-{secrets.token_hex(8)}"
            os.symlink(
                f"generations/{generation_name}",
                temporary_link,
                dir_fd=runtime_descriptor,
            )
            os.replace(
                temporary_link,
                "current",
                src_dir_fd=runtime_descriptor,
                dst_dir_fd=runtime_descriptor,
            )
            os.fsync(runtime_descriptor)
        except BaseException:
            if temporary_link is not None:
                try:
                    os.unlink(temporary_link, dir_fd=runtime_descriptor)
                except FileNotFoundError:
                    pass
            try:
                active_target = os.readlink("current", dir_fd=runtime_descriptor)
            except OSError:
                active_target = None
            if active_target != f"generations/{generation_name}":
                shutil.rmtree(generation, ignore_errors=True)
            raise
        return OperationReport("project", "ok", tuple(projected))
    finally:
        if generation_descriptor is not None:
            os.close(generation_descriptor)
        if generations_descriptor is not None:
            os.close(generations_descriptor)
        if runtime_descriptor is not None:
            os.close(runtime_descriptor)
        os.close(repository_boundary_descriptor)


def verify_repository(layout: Layout, runner: Runner) -> OperationReport:
    repository_descriptor, secrets_descriptor = _open_repository_secrets(layout.repo)
    try:
        try:
            git_descriptor = os.open(
                ".git",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=repository_descriptor,
            )
        except OSError as error:
            raise ValueError("local Git repository is missing") from error
        else:
            os.close(git_descriptor)
        recipient = _recipient(layout, runner)
        expected_rule = (
            "creation_rules:\n"
            "  - path_regex: ^secrets/.*[.]sops[.]json$\n"
            f"    age: {recipient}\n"
        )
        policy = _read_bounded_regular_file_at(
            repository_descriptor, ".sops.yaml", 64 * 1024, "SOPS policy"
        )
        try:
            policy_text = policy.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("SOPS policy must be UTF-8") from error
        if policy_text != expected_rule:
            raise ValueError("SOPS policy does not match the host recipient")
        verified: list[str] = []
        for name in sorted(
            item for item in os.listdir(secrets_descriptor) if item.endswith(".sops.json")
        ):
            ciphertext = _read_bounded_regular_file_at(
                secrets_descriptor, name, 4 * 1024 * 1024, "encrypted document"
            )
            if _encrypted_recipients(ciphertext) != [recipient]:
                raise ValueError(
                    "encrypted document does not contain exactly the host recipient"
                )
            _parse_document(runner.decrypt(ciphertext, layout.identity))
            verified.append(f"secrets/{name}")
        return OperationReport("verify", "ok", tuple(verified))
    finally:
        os.close(secrets_descriptor)
        os.close(repository_descriptor)


def initialize_repository(
    layout: Layout, runner: Runner, *, imported_identity: str | None = None
) -> OperationReport:
    repository = Path(os.path.abspath(layout.repo))
    identity = Path(os.path.abspath(layout.identity))
    runtime = Path(os.path.abspath(layout.runtime))
    if identity.is_relative_to(repository):
        raise ValueError("identity must remain outside repository")
    if runtime.is_relative_to(repository):
        raise ValueError("runtime plaintext must remain outside repository")
    repository_descriptor = _open_absolute_directory(layout.repo, create=True)
    secrets_descriptor: int | None = None
    try:
        subprocess.run(
            ("git", "init", "--quiet", f"/proc/self/fd/{repository_descriptor}"),
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", "")},
            pass_fds=(repository_descriptor,),
        )
        try:
            secrets_descriptor = _open_or_create_child(
                repository_descriptor, "secrets", 0o700
            )
        except OSError as error:
            raise ValueError("secrets must be a regular directory") from error
        parent_descriptor = _open_identity_parent(layout.identity, create=True)
        try:
            try:
                identity_metadata = os.stat(
                    layout.identity.name, dir_fd=parent_descriptor, follow_symlinks=False
                )
            except FileNotFoundError:
                identity_exists = False
            else:
                identity_exists = True
                if stat.S_ISLNK(identity_metadata.st_mode):
                    raise ValueError("identity must be a regular file")
            if identity_exists:
                identity_value = _validated_identity(layout.identity)
                if (
                    imported_identity is not None
                    and identity_value.strip() != imported_identity.strip()
                ):
                    raise ValueError(
                        "refusing to replace existing identity with different identity"
                    )
                recipient = runner.recipient_for_identity(identity_value)
            else:
                if imported_identity is None:
                    identity_value, recipient = runner.generate_identity()
                else:
                    identity_value = imported_identity
                    recipient = runner.recipient_for_identity(identity_value)
                descriptor = os.open(
                    layout.identity.name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent_descriptor,
                )
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(identity_value.rstrip("\n") + "\n")
        finally:
            os.close(parent_descriptor)
        recipient = _validate_recipient(recipient)
        policy = (
            "creation_rules:\n"
            "  - path_regex: ^secrets/.*[.]sops[.]json$\n"
            "    age: " + recipient + "\n"
        ).encode("utf-8")
        descriptor = os.open(
            ".sops.yaml",
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=repository_descriptor,
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(policy)
    finally:
        if secrets_descriptor is not None:
            os.close(secrets_descriptor)
        os.close(repository_descriptor)
    return OperationReport("initialize", "ok", (".sops.yaml",))


def main(
    argv: list[str] | None = None,
    *,
    runner: Runner | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m bootstrap.secret_custody")
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    initialize = commands.add_parser("initialize")
    initialize.add_argument("--import-identity", type=Path)
    seal = commands.add_parser("seal")
    seal.add_argument("name")
    project = commands.add_parser("project")
    project.add_argument("name")
    commands.add_parser("verify")
    arguments = parser.parse_args(argv)
    input_stream = sys.stdin if stdin is None else stdin
    output_stream = sys.stdout if stdout is None else stdout
    selected_runner = SopsRunner() if runner is None else runner
    layout = Layout(arguments.repo, arguments.identity, arguments.runtime)
    try:
        if arguments.command == "initialize":
            imported_identity = None
            if arguments.import_identity is not None:
                source = arguments.import_identity
                if source.is_symlink() or not source.is_file() or source.stat().st_size > 64 * 1024:
                    raise ValueError("import identity must be a bounded regular file")
                imported_identity = source.read_text(encoding="utf-8")
            report = initialize_repository(
                layout, selected_runner, imported_identity=imported_identity
            )
        elif arguments.command == "seal":
            value = input_stream.read(2 * 1024 * 1024 + 1)
            plaintext = value if isinstance(value, bytes) else value.encode("utf-8")
            report = seal_document(layout, selected_runner, arguments.name, plaintext)
        elif arguments.command == "project":
            report = project_document(layout, selected_runner, arguments.name)
        else:
            report = verify_repository(layout, selected_runner)
        status = 0
    except (OSError, RuntimeError, ValueError, UnicodeError):
        report = OperationReport(arguments.command, "error")
        status = 1
    output_stream.write(
        json.dumps(report.to_dict(), separators=(",", ":"), sort_keys=True) + "\n"
    )
    return status


if __name__ == "__main__":
    raise SystemExit(main())
