"""Validate identifier-only backup evidence against committed project metadata."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import time
import unicodedata
from typing import Any

from catalog.publication import _run_git_process
from catalog.schema import OperationBudget, OperationLimits, ProjectMetadata, ValidationError


_EVIDENCE_KEYS = {
    "schema_version", "service_id", "configuration_commit", "observed_at",
    "backup_artifact_id", "restore_result", "metadata_sha256",
}
_SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}")
_PROJECT_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ARTIFACT_ID = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_OID = {"sha1": re.compile(r"[0-9a-f]{40}"), "sha256": re.compile(r"[0-9a-f]{64}")}
_MAX_EVIDENCE_BYTES = 16 * 1024
_MAX_JSON_DEPTH = 8
_MAX_JSON_OBJECTS = 128
_MAX_TREE_ENTRIES = 4096
_MAX_PROJECT_BYTES = 64 * 1024 * 1024
_FORBIDDEN_TEXT = re.compile(
    r"(?:^|[^a-z0-9])(?:password|passwd|dsn|uri|url)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_FORBIDDEN_ARTIFACT_ROOTS = (
    "payload", "archive", "database", "privatekey", "projectedplaintext",
    "applicationdata", "runtimestate", "credential", "secret", "token",
    "volume", "socket", "rawdata", "backupdata", "runtimedata", "appdata",
    "rawcontent", "sqlite",
)
_ARTIFACT_CONTEXT_ROOTS = (
    "backup", "data", "payload", "private", "secret", "token", "database",
    "volume", "socket",
)
_ARTIFACT_ACTION_ROOTS = ("content", "bytes", "image", "dump", "export", "copy", "store")
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_OPEN_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_ERROR = "backup evidence validation refused"
_CONCRETE_PATH = type(Path())


class BackupEvidenceError(ValueError):
    """A fixed, redacted backup-evidence validation failure."""


@dataclass(frozen=True)
class BackupEvidence:
    schema_version: int
    service_id: str
    configuration_commit: str
    observed_at: str
    backup_artifact_id: str
    restore_result: str
    metadata_sha256: str


def _refused(cause: BaseException | None = None) -> BackupEvidenceError:
    error = BackupEvidenceError(_ERROR)
    if cause is not None:
        error.__cause__ = cause
    return error


def _identity(value: os.stat_result) -> tuple[int, int, int, int, int, int, int, int]:
    return (
        value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
        value.st_uid, value.st_size, value.st_mtime_ns, value.st_ctime_ns,
    )


def _open_absolute_directory(path: Path) -> tuple[int, list[int]]:
    if type(path) is not _CONCRETE_PATH or not path.is_absolute() or Path(os.path.abspath(path)) != path:
        raise _refused()
    descriptors: list[int] = []
    descriptor = os.open(path.anchor, _OPEN_DIR)
    descriptors.append(descriptor)
    try:
        for component in path.parts[1:]:
            descriptor = os.open(component, _OPEN_DIR, dir_fd=descriptor)
            descriptors.append(descriptor)
        return descriptor, descriptors
    except BaseException:
        for item in reversed(descriptors):
            os.close(item)
        raise


def _read_exact_file(descriptor: int, limit: int, budget: OperationBudget) -> bytes:
    before = os.fstat(descriptor)
    if (
        not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
        or before.st_uid != os.geteuid() or before.st_mode & 0o777 != 0o600
        or before.st_size < 1 or before.st_size > limit
    ):
        raise _refused()
    budget.ensure_filesystem_bytes(before.st_size)
    chunks: list[bytes] = []
    remaining = before.st_size
    while remaining:
        budget.check()
        chunk = os.read(descriptor, min(65536, remaining))
        if not chunk:
            raise _refused()
        chunks.append(chunk)
        remaining -= len(chunk)
    if os.read(descriptor, 1) or _identity(os.fstat(descriptor)) != _identity(before):
        raise _refused()
    raw = b"".join(chunks)
    budget.charge_file_read(len(raw))
    return raw


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _refused()
        result[key] = value
    return result


def _bounded_json(raw: bytes) -> dict[str, Any]:
    try:
        document = json.loads(
            raw, object_pairs_hook=_unique_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(_refused()),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, MemoryError, ValueError) as exc:
        if isinstance(exc, BackupEvidenceError):
            raise
        raise _refused(exc)
    objects = 0

    def visit(value: Any, depth: int) -> None:
        nonlocal objects
        if depth > _MAX_JSON_DEPTH:
            raise _refused()
        objects += 1
        if objects > _MAX_JSON_OBJECTS:
            raise _refused()
        if isinstance(value, dict):
            for key, item in value.items():
                if type(key) is not str:
                    raise _refused()
                visit(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                visit(item, depth + 1)
        elif value is not None and type(value) not in (str, int, bool):
            raise _refused()

    visit(document, 1)
    if type(document) is not dict:
        raise _refused()
    return document


def _canonical_bytes(document: dict[str, Any]) -> bytes:
    try:
        return (json.dumps(
            document, ensure_ascii=False, allow_nan=False,
            separators=(",", ":"), sort_keys=True,
        ) + "\n").encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise _refused(exc)


def _compound_forms(value: str) -> frozenset[str]:
    folded = unicodedata.normalize("NFC", value).casefold()
    tokens = tuple(filter(None, re.split(r"[^a-z0-9]+", folded)))
    forms: set[str] = set(tokens)
    for start in range(len(tokens)):
        joined = ""
        for token in tokens[start:]:
            joined += token
            forms.add(joined)
    return frozenset(forms)


def _forbidden_artifact_semantics(forms: frozenset[str]) -> bool:
    for form in forms:
        if any(root in form for root in _FORBIDDEN_ARTIFACT_ROOTS):
            return True
        for context in _ARTIFACT_CONTEXT_ROOTS:
            for action in _ARTIFACT_ACTION_ROOTS:
                if f"{context}{action}" in form or f"{action}{context}" in form:
                    return True
    return False


def _validate_document(raw: bytes) -> BackupEvidence:
    document = _bounded_json(raw)
    if set(document) != _EVIDENCE_KEYS or _canonical_bytes(document) != raw:
        raise _refused()
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise _refused()
    for key in _EVIDENCE_KEYS - {"schema_version"}:
        if type(document[key]) is not str:
            raise _refused()
    service_id = document["service_id"]
    commit = document["configuration_commit"]
    observed = document["observed_at"]
    artifact = document["backup_artifact_id"]
    result = document["restore_result"]
    digest = document["metadata_sha256"]
    if _SERVICE_ID.fullmatch(service_id) is None or _DIGEST.fullmatch(digest) is None:
        raise _refused()
    if _TIMESTAMP.fullmatch(observed) is None:
        raise _refused()
    try:
        parsed = datetime.strptime(observed, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise _refused(exc)
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != observed:
        raise _refused()
    artifact_nfc = unicodedata.normalize("NFC", artifact)
    artifact_casefold = artifact_nfc.casefold()
    compound_forms = _compound_forms(artifact_casefold)
    if (
        not artifact or len(artifact.encode("utf-8")) > 128
        or artifact_nfc != artifact
        or artifact_casefold != artifact
        or any(unicodedata.category(character)[0] in {"C", "Z"} for character in artifact)
        or _ARTIFACT_ID.fullmatch(artifact) is None
        or artifact in {".", ".."}
        or not compound_forms
        or _FORBIDDEN_TEXT.search(artifact) is not None
        or _forbidden_artifact_semantics(compound_forms)
    ):
        raise _refused()
    if result not in {"verified", "failed", "not-tested"}:
        raise _refused()
    return BackupEvidence(1, service_id, commit, observed, artifact, result, digest)


def _reject_git_indirection(git_fd: int) -> None:
    for relative in (("info", "grafts"), ("shallow",), ("objects", "info", "alternates")):
        descriptor = os.dup(git_fd)
        try:
            for component in relative[:-1]:
                try:
                    child = os.open(component, _OPEN_DIR, dir_fd=descriptor)
                except FileNotFoundError:
                    break
                os.close(descriptor)
                descriptor = child
            else:
                try:
                    metadata = os.stat(relative[-1], dir_fd=descriptor, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != 0:
                    raise _refused()
        finally:
            os.close(descriptor)


def _git(git_fd: int, repository_fd: int, arguments: tuple[str, ...], budget: OperationBudget) -> bytes:
    _reject_git_indirection(git_fd)
    command = [
        "/usr/bin/git", "--no-replace-objects",
        f"--git-dir=/proc/self/fd/{git_fd}",
        f"--work-tree=/proc/self/fd/{repository_fd}", "--no-optional-locks",
        "--literal-pathspecs", "-c", "core.quotepath=false", "-c", "core.autocrlf=false",
        "-c", "core.filemode=true", "-c", "core.fsmonitor=false", "-c", "maintenance.auto=false",
        "-c", "gc.auto=0", "-c", "gc.autoDetach=false", "-c", "core.attributesFile=/dev/null",
        "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
        "-c", "credential.interactive=false", "-c", "protocol.allow=never", *arguments,
    ]
    environment = {
        "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
        "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
    }
    try:
        return _run_git_process(command, (git_fd, repository_fd), environment, budget)
    except BaseException as exc:
        raise _refused(exc)


def _tree_entries(raw: bytes, budget: OperationBudget) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for record in raw.split(b"\0"):
        budget.charge_validation_object()
        if not record:
            continue
        if len(entries) >= _MAX_TREE_ENTRIES:
            raise _refused()
        try:
            header, encoded_path = record.split(b"\t", 1)
            mode, kind, oid = header.split(b" ", 2)
            path = encoded_path.decode("utf-8")
            mode_text, kind_text, oid_text = mode.decode("ascii"), kind.decode("ascii"), oid.decode("ascii")
        except (ValueError, UnicodeDecodeError) as exc:
            raise _refused(exc)
        pure = PurePosixPath(path)
        if (
            kind_text != "blob" or mode_text not in {"100644", "100755"}
            or not path or pure.is_absolute() or str(pure) != path or ".." in pure.parts
            or unicodedata.normalize("NFC", path) != path
            or any(ord(character) < 32 or ord(character) == 127 for character in path)
        ):
            raise _refused()
        entries.append((path, mode_text, oid_text))
    if len({path.casefold() for path, _, _ in entries}) != len(entries):
        raise _refused()
    return entries


def _metadata_service(raw: bytes) -> tuple[str, str, str]:
    document = _bounded_json(raw)
    service = document.get("service_id")
    project = document.get("project_name")
    host = document.get("designated_host")
    if type(service) is not str or type(project) is not str or type(host) is not str:
        raise _refused()
    return service, project, host


def _validate_committed_metadata(
    evidence: BackupEvidence, git_fd: int, repository_fd: int, budget: OperationBudget,
) -> None:
    try:
        object_format = _git(git_fd, repository_fd, ("rev-parse", "--show-object-format"), budget).decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise _refused(exc)
    oid_pattern = _OID.get(object_format)
    if oid_pattern is None or oid_pattern.fullmatch(evidence.configuration_commit) is None:
        raise _refused()
    try:
        kind = _git(git_fd, repository_fd, ("cat-file", "-t", evidence.configuration_commit), budget).decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise _refused(exc)
    if kind != "commit":
        raise _refused()
    raw_tree = _git(
        git_fd, repository_fd,
        ("ls-tree", "-rz", "--full-tree", evidence.configuration_commit, "--", "projects"), budget,
    )
    entries = _tree_entries(raw_tree, budget)
    metadata_matches: list[tuple[str, bytes, str]] = []
    blobs: dict[str, bytes] = {}
    total = 0
    for path, mode, oid in entries:
        parts = PurePosixPath(path).parts
        if len(parts) == 3 and parts[0] == "projects" and parts[2] == "project.metadata.json":
            if _PROJECT_ID.fullmatch(parts[1]) is None:
                raise _refused()
            content = _git(git_fd, repository_fd, ("cat-file", "blob", oid), budget)
            total += len(content)
            if total > _MAX_PROJECT_BYTES:
                raise _refused()
            service, project, _host = _metadata_service(content)
            if service == evidence.service_id:
                metadata_matches.append((project, content, path))
                blobs[path] = content
    if len(metadata_matches) != 1:
        raise _refused()
    project_name, metadata_raw, metadata_path = metadata_matches[0]
    if metadata_path != f"projects/{project_name}/project.metadata.json":
        raise _refused()
    if hashlib.sha256(metadata_raw).hexdigest() != evidence.metadata_sha256:
        raise _refused()

    prefix = f"projects/{project_name}/"
    selected = [(path, mode, oid) for path, mode, oid in entries if path.startswith(prefix)]
    if not selected or any(PurePosixPath(path).parts[:2] != ("projects", project_name) for path, _, _ in selected):
        raise _refused()
    with tempfile.TemporaryDirectory(prefix="wildstone-evidence-") as directory:
        root = Path(directory)
        projects = root / "projects"
        project = projects / project_name
        project.mkdir(parents=True, mode=0o700)
        for path, mode, oid in selected:
            relative = PurePosixPath(path).relative_to(PurePosixPath("projects") / project_name)
            destination = project.joinpath(*relative.parts)
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            content = blobs.get(path)
            if content is None:
                content = _git(git_fd, repository_fd, ("cat-file", "blob", oid), budget)
                total += len(content)
                if total > _MAX_PROJECT_BYTES:
                    raise _refused()
            budget.charge_namespace_entry()
            budget.charge_file_operation()
            budget.charge_filesystem_bytes(len(content))
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o700 if mode == "100755" else 0o600)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                descriptor = -1
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
        _service, _project, host = _metadata_service(metadata_raw)
        try:
            metadata = ProjectMetadata.from_json(
                metadata_raw, project, {host: {project_name}}, operation_budget=budget,
            )
        except (OSError, ValidationError, ValueError) as exc:
            raise _refused(exc)
        if metadata.service_id != evidence.service_id or metadata.project_name != project_name:
            raise _refused()


def validate_backup_evidence(
    repository: Path, evidence_path: Path, *, operation_budget: OperationBudget | None = None,
) -> BackupEvidence:
    """Validate one canonical mode-0600 evidence file and its exact commit link."""

    if (
        type(repository) is not _CONCRETE_PATH
        or type(evidence_path) is not _CONCRETE_PATH
        or not repository.is_absolute()
        or not evidence_path.is_absolute()
        or Path(os.path.abspath(repository)) != repository
        or Path(os.path.abspath(evidence_path)) != evidence_path
    ):
        raise _refused()
    repository = Path(os.path.abspath(repository))
    evidence_path = Path(os.path.abspath(evidence_path))
    if operation_budget is not None and type(operation_budget) is not OperationBudget:
        raise _refused()
    budget = operation_budget or OperationBudget.start(OperationLimits(
            elapsed_seconds=30.0, filesystem_entries=8192, filesystem_files=4096,
            filesystem_bytes=160 * 1024 * 1024, validation_objects=131072,
            git_calls=4100, git_output_bytes=96 * 1024 * 1024,
            subprocesses=4100, subprocess_output_bytes=96 * 1024 * 1024,
            subprocess_seconds=30.0,
        ))
    descriptors: list[int] = []
    evidence_fd = -1
    try:
        repository_fd, chain = _open_absolute_directory(repository)
        descriptors.extend(chain)
        repository_identity = _identity(os.fstat(repository_fd))
        git_fd = os.open(".git", _OPEN_DIR, dir_fd=repository_fd)
        descriptors.append(git_fd)
        _reject_git_indirection(git_fd)
        git_identity = _identity(os.fstat(git_fd))
        if _identity(os.stat(".git", dir_fd=repository_fd, follow_symlinks=False)) != git_identity:
            raise _refused()
        recovery_fd = os.open("recovery", _OPEN_DIR, dir_fd=repository_fd)
        descriptors.append(recovery_fd)
        recovery_identity = _identity(os.fstat(recovery_fd))
        if _identity(os.stat("recovery", dir_fd=repository_fd, follow_symlinks=False)) != recovery_identity:
            raise _refused()
        evidence_dir_fd = os.open("evidence", _OPEN_DIR, dir_fd=recovery_fd)
        descriptors.append(evidence_dir_fd)
        evidence_directory_identity = _identity(os.fstat(evidence_dir_fd))
        if _identity(os.stat("evidence", dir_fd=recovery_fd, follow_symlinks=False)) != evidence_directory_identity:
            raise _refused()
        relative_parent = repository / "recovery" / "evidence"
        if evidence_path.parent != relative_parent or evidence_path.name in {"", ".", ".."}:
            raise _refused()
        with os.scandir(evidence_dir_fd) as entries:
            names = sorted(entry.name for entry in islice(entries, 4097))
        for _name in names:
            budget.charge_namespace_entry()
        if (
            len(names) > 4096
            or len({name.casefold() for name in names}) != len(names)
            or any(
                unicodedata.normalize("NFC", name) != name
                or re.fullmatch(r"svc_[0-9a-f]{32}[.]json", name) is None
                for name in names
            )
        ):
            raise _refused()
        evidence_fd = os.open(evidence_path.name, _OPEN_FILE, dir_fd=evidence_dir_fd)
        raw = _read_exact_file(evidence_fd, _MAX_EVIDENCE_BYTES, budget)
        evidence = _validate_document(raw)
        if evidence_path.name != f"{evidence.service_id}.json":
            raise _refused()
        evidence_identity = _identity(os.fstat(evidence_fd))
        _validate_committed_metadata(evidence, git_fd, repository_fd, budget)
        budget.check()
        with os.scandir(evidence_dir_fd) as entries:
            final_names = sorted(entry.name for entry in islice(entries, 4097))
        for _name in final_names:
            budget.charge_namespace_entry()
        if (
            _identity(os.fstat(repository_fd)) != repository_identity
            or _identity(os.fstat(git_fd)) != git_identity
            or _identity(os.stat(".git", dir_fd=repository_fd, follow_symlinks=False)) != git_identity
            or _identity(os.fstat(recovery_fd)) != recovery_identity
            or _identity(os.stat("recovery", dir_fd=repository_fd, follow_symlinks=False)) != recovery_identity
            or _identity(os.fstat(evidence_dir_fd)) != evidence_directory_identity
            or _identity(os.stat("evidence", dir_fd=recovery_fd, follow_symlinks=False)) != evidence_directory_identity
            or final_names != names
            or _identity(os.fstat(evidence_fd)) != evidence_identity
            or _identity(os.stat(evidence_path.name, dir_fd=evidence_dir_fd, follow_symlinks=False)) != evidence_identity
        ):
            raise _refused()
        os.lseek(evidence_fd, 0, os.SEEK_SET)
        if _read_exact_file(evidence_fd, _MAX_EVIDENCE_BYTES, budget) != raw:
            raise _refused()
        return evidence
    except BackupEvidenceError:
        raise
    except BaseException as exc:
        raise _refused(exc)
    finally:
        if evidence_fd >= 0:
            os.close(evidence_fd)
        for descriptor in reversed(descriptors):
            os.close(descriptor)
