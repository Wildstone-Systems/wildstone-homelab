"""Bounded, read-only preparation of one project publication candidate."""

from __future__ import annotations

import importlib.util
import fcntl
import ctypes
import hashlib
import json
import os
import re
import selectors
import secrets
import signal
import stat
import subprocess
import sys
import time
import types
import unicodedata
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Protocol

from catalog.render import (
    candidate_render_bindings_from_inventory,
    canonical_project_digest,
    compose_fixture_environment_from_inventory,
    render_catalog_project,
    require_reviewed_installation_policy,
)
from catalog.schema import (
    MAX_COLLECTION_ITEMS,
    MAX_HOST_ASSIGNMENTS,
    MAX_KNOWN_HOSTS,
    MAX_PROJECT_DEPTH,
    MAX_PROJECT_FILES,
    MAX_PROJECT_OBJECTS,
    MAX_PROJECT_TOTAL_BYTES,
    MAX_SIBLING_PROJECTS,
    CatalogReference,
    OperationBudget,
    OperationLimits,
    OperationUsage,
    ProjectMetadata,
    ValidationError,
    inventory_project_files,
    load_bounded_json,
    validate_canonical_project_path,
    validate_host_id,
    validate_project_name,
    validate_project_relative_path,
    validate_service_id,
)


_PROJECT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}")
_HOST_ID = re.compile(r"host_[0-9a-f]{32}")
_OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
_OPEN_FILE = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
PUBLICATION_OPERATION_LIMITS = OperationLimits(
    git_calls=176,
    git_output_bytes=16 * 1024 * 1024,
    subprocesses=176,
)
PUBLICATION_CLEANUP_EMERGENCY_LIMITS = OperationLimits(
    elapsed_seconds=10.0,
    filesystem_entries=MAX_PROJECT_OBJECTS + 16,
    filesystem_files=MAX_PROJECT_OBJECTS + 16,
    filesystem_bytes=MAX_PROJECT_TOTAL_BYTES,
    validation_objects=(MAX_PROJECT_OBJECTS + 16) * 4,
    subprocesses=0,
    subprocess_seconds=1.0,
)
_MAX_GIT_OUTPUT = 4 * 1024 * 1024
_STATUS_ARGUMENTS = (
    "status", "--porcelain=v1", "-z", "--no-renames",
    "--untracked-files=all", "--ignored=matching",
)
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2
_CONCRETE_PATH_TYPE = type(Path())
JOURNAL_PHASES = (
    "prepared", "candidate-verified", "publication-started", "files-published",
    "index-verified", "commit-attempted", "commit-verified",
    "classification-verified",
)
PUBLICATION_FAULT_BOUNDARY_NAMES = (
    *(f"phase_{phase}_journal_write" for phase in JOURNAL_PHASES),
    "journal_temp_write", "journal_temp_fsync", "journal_rename",
    "journal_dir_fsync", "namespace_noreplace", "namespace_exchange",
    "namespace_rollback", "staging_add", "index_verification",
    "commit_launch", "commit_response", "postcommit_readback",
    "host_authority_capture", "classification_start", "classification_result",
    "journal_cleanup_unlink",
    "journal_cleanup_dir_fsync", "private_cleanup", "private_quarantine",
)
PUBLICATION_FAULT_BOUNDARIES = tuple(
    event for boundary in PUBLICATION_FAULT_BOUNDARY_NAMES
    for event in ("before_" + boundary, "after_" + boundary)
)
_JOURNAL_KEYS = {
    "schema_version", "request_id", "project_name", "service_id", "pre_head",
    "pre_index_tree", "expected_candidate_digest", "expected_paths",
    "expected_state", "phase", "repository_identity", "projects_identity",
    "session_identity",
}
_MAX_JOURNAL_BYTES = 128 * 1024



class PublicationError(RuntimeError):
    """A redacted publication-preparation refusal."""


class PublicationRecoveryRequired(PublicationError):
    """Owned private evidence could not be safely removed."""

    def __init__(self, recovery_handle: str) -> None:
        super().__init__("publication preparation recovery required")
        self.recovery_handle = recovery_handle


class CustodyAction(Enum):
    """Closed operator intents; these values are never ownership states."""

    PUBLISH = "publish"
    ADOPT = "adopt"
    RESET = "reset"


_RESET_CAPABILITY = object()
_ACTION_PUBLISH_CAPABILITY = object()


@dataclass(frozen=True)
class ActionIntent:
    action: CustodyAction
    project_name: str
    service_id: str
    observing_host: str
    source: str
    diff_evidence: PrivateDiffEvidence | None = None


@dataclass(frozen=True)
class GitResetSource:
    commit: str


@dataclass(frozen=True)
class CatalogResetSource:
    reference: CatalogReference


@dataclass(frozen=True)
class ResetRequest:
    project_name: str
    service_id: str
    observing_host: str
    known_hosts: Mapping[str, object]
    source: GitResetSource | CatalogResetSource
    catalog_path: Path
    catalog_source_root: Path
    repository_root: Path
    transaction_root: Path
    private_diff_root: Path
    prohibited_roots: tuple[Path, ...]


@dataclass(frozen=True)
class PrivateDiffEvidence:
    path: Path
    sha256: str
    identity: tuple[int, int, int, int, int, int, int]
    root_identity: tuple[int, int, int] | None = None
    root_entries: tuple[str, ...] = ()


@dataclass(frozen=True)
class PublicationResult:
    project_name: str
    commit: str
    parent_commit: str
    state: str


@dataclass(frozen=True)
class RecoveryResult:
    project_name: str
    outcome: str


@dataclass(frozen=True)
class RecoveryRequest:
    repository_root: Path
    catalog_path: Path
    catalog_source_root: Path
    known_hosts_path: Path
    observing_host: str
    project_name: str
    transaction_root: Path


def _sanitize_recovery_request(request: object) -> RecoveryRequest:
    if type(request) is not RecoveryRequest:
        raise PublicationError("publication recovery refused")
    if (
        type(request.repository_root) is not _CONCRETE_PATH_TYPE
        or type(request.catalog_path) is not _CONCRETE_PATH_TYPE
        or type(request.catalog_source_root) is not _CONCRETE_PATH_TYPE
        or type(request.known_hosts_path) is not _CONCRETE_PATH_TYPE
        or type(request.transaction_root) is not _CONCRETE_PATH_TYPE
        or type(request.project_name) is not str
        or _PROJECT.fullmatch(request.project_name) is None
        or type(request.observing_host) is not str
        or _HOST_ID.fullmatch(request.observing_host) is None
    ):
        raise PublicationError("publication recovery refused")
    if request.project_name == "managed":
        raise PublicationError("publication recovery refused")
    try:
        repository = _canonical_path(request.repository_root, directory=True)
        catalog = _canonical_path(request.catalog_path, directory=False)
        catalog_source = _canonical_path(request.catalog_source_root, directory=True)
        known_hosts = _canonical_path(request.known_hosts_path, directory=False)
        transaction = _canonical_path(request.transaction_root, directory=True)
    except PublicationError as exc:
        raise PublicationError("publication recovery refused") from exc
    if _overlap(repository, transaction):
        raise PublicationError("publication recovery refused")
    return RecoveryRequest(
        repository, catalog, catalog_source, known_hosts,
        request.observing_host, request.project_name, transaction,
    )


@dataclass(frozen=True)
class PublicationRequest:
    source_directory: Path
    project_name: str
    service_id: str
    known_hosts: Mapping[str, object]
    observing_host: str
    catalog_ref: CatalogReference | None
    catalog_path: Path
    catalog_source_root: Path
    allowlist: Path
    repository_root: Path
    transaction_root: Path
    action_intent: ActionIntent | None = None
    _reset_capability: object | None = field(default=None, repr=False, compare=False)


def _sanitize_request(request: object) -> PublicationRequest:
    if type(request) is not PublicationRequest:
        raise PublicationError("publication preparation refused")
    if (
        type(request.project_name) is not str
        or type(request.service_id) is not str
        or type(request.observing_host) is not str
    ):
        raise PublicationError("publication preparation refused")
    path_fields = (
        request.source_directory, request.catalog_path,
        request.catalog_source_root, request.allowlist,
        request.repository_root, request.transaction_root,
    )
    if any(type(value) not in (str, _CONCRETE_PATH_TYPE) for value in path_fields):
        raise PublicationError("publication preparation refused")
    reference = request.catalog_ref
    if reference is not None:
        try:
            reference = _sanitize_catalog_reference(reference)
        except PublicationError as exc:
            raise PublicationError("publication preparation refused") from exc
    known_hosts = request.known_hosts
    if type(known_hosts) is not dict or len(known_hosts) > MAX_KNOWN_HOSTS:
        raise PublicationError("publication preparation refused")
    copied_hosts: dict[str, tuple[str, ...]] = {}
    assignment_count = 0
    for host, assignments in known_hosts.items():
        if type(host) is not str or type(assignments) not in (list, tuple):
            raise PublicationError("publication preparation refused")
        if len(assignments) > MAX_COLLECTION_ITEMS:
            raise PublicationError("publication preparation refused")
        copied: list[str] = []
        for assignment in assignments:
            if type(assignment) is not str:
                raise PublicationError("publication preparation refused")
            copied.append(assignment)
        assignment_count += len(copied)
        if assignment_count > MAX_HOST_ASSIGNMENTS:
            raise PublicationError("publication preparation refused")
        copied_hosts[host] = tuple(copied)
    intent = request.action_intent
    if intent is None:
        intent = ActionIntent(
            CustodyAction.PUBLISH, request.project_name, request.service_id,
            request.observing_host, "working-tree",
        )
    else:
        try:
            intent = _sanitize_action_intent(intent)
        except PublicationError as exc:
            raise PublicationError("publication preparation refused") from exc
    sanitized = PublicationRequest(
        source_directory=request.source_directory,
        project_name=request.project_name,
        service_id=request.service_id,
        known_hosts=copied_hosts,
        observing_host=request.observing_host,
        catalog_ref=reference,
        catalog_path=request.catalog_path,
        catalog_source_root=request.catalog_source_root,
        allowlist=request.allowlist,
        repository_root=request.repository_root,
        transaction_root=request.transaction_root,
        action_intent=intent,
        _reset_capability=request._reset_capability,
    )
    _validate_action_intent(intent, sanitized)
    return sanitized


@dataclass(frozen=True)
class PlanFile:
    path: str
    executable: bool
    content: bytes
    mode: int


def _journal_document(plan: "PublicationPlan", phase: str) -> dict[str, object]:
    if phase not in JOURNAL_PHASES:
        raise PublicationError("publication refused")
    return {
        "schema_version": 1,
        "request_id": plan._session.name.removeprefix("publication-"),
        "project_name": plan.project_name,
        "service_id": plan.service_id,
        "pre_head": plan._prepared_head,
        "pre_index_tree": plan._prepared_index_tree,
        "expected_candidate_digest": canonical_project_digest(
            (item.path, item.executable, item.content) for item in plan.inventory
        ),
        "expected_paths": [
            {
                "path": item.path,
                "hash": hashlib.sha256(item.content).hexdigest(),
                "mode": "100755" if item.executable else "100644",
            }
            for item in plan.inventory
        ],
        "expected_state": plan.expected_state,
        "phase": phase,
        "repository_identity": {
            "device": plan._projects_namespace.repository_identity[0],
            "inode": plan._projects_namespace.repository_identity[1],
        },
        "projects_identity": {
            "device": plan._projects_namespace.projects_identity[0],
            "inode": plan._projects_namespace.projects_identity[1],
        },
        "session_identity": {
            "device": plan._session.session_identity[0],
            "inode": plan._session.session_identity[1],
        },
    }


def _encode_journal(document: Mapping[str, object]) -> bytes:
    if type(document) is not dict:
        raise ValueError
    paths = document.get("expected_paths")
    if type(paths) is not list:
        raise ValueError
    for record in paths:
        if type(record) is not dict or type(record.get("path")) is not str:
            raise ValueError
        try:
            validate_project_relative_path(record["path"])
        except ValidationError as exc:
            raise ValueError from exc
    return (
        json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")


def _write_journal(
    plan: "PublicationPlan", phase: str, *, create: bool, fault=None,
) -> None:
    document = _journal_document(plan, phase)
    raw = _encode_journal(document)
    budget = plan._operation_budget
    budget.ensure_filesystem_bytes(len(raw))
    directory_fd = plan._session.session_fd
    budget.charge_durable_inspection()
    os.fchmod(directory_fd, 0o700)
    temporary = ".journal-" + secrets.token_hex(8)
    descriptor = -1
    try:
        budget.charge_namespace_entry()
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        os.fchmod(descriptor, 0o600)
        created = os.fstat(descriptor)
        if (
            not stat.S_ISREG(created.st_mode) or created.st_nlink != 1
            or stat.S_IMODE(created.st_mode) != 0o600
            or created.st_uid != os.geteuid()
        ):
            raise PublicationRecoveryRequired(plan._session.name)
        if fault is not None:
            fault("before_journal_temp_write", plan)
        written = os.write(descriptor, raw)
        if written != len(raw):
            raise OSError("short journal write")
        budget.charge_filesystem_bytes(written)
        if fault is not None:
            fault("after_journal_temp_write", plan)
        budget.charge_durable_inspection()
        if fault is not None:
            fault("before_journal_temp_fsync", plan)
        os.fsync(descriptor)
        if fault is not None:
            fault("after_journal_temp_fsync", plan)
        os.close(descriptor)
        descriptor = -1
        if create:
            try:
                os.stat("journal.json", dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise PublicationRecoveryRequired(plan._session.name)
        budget.charge_namespace_entry()
        if fault is not None:
            fault("before_journal_rename", plan)
        os.replace(temporary, "journal.json", src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        if fault is not None:
            fault("after_journal_rename", plan)
        budget.charge_durable_inspection()
        if fault is not None:
            fault("before_journal_dir_fsync", plan)
        os.fsync(directory_fd)
        if fault is not None:
            fault("after_journal_dir_fsync", plan)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        restore = (
            OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS)
            if budget.exhausted() else budget
        )
        restore.charge_durable_inspection()
        os.fchmod(directory_fd, 0o500)


def _validate_journal_value(value: object, depth: int = 0) -> None:
    if depth > 4:
        raise ValueError
    if type(value) is dict:
        if len(value) > MAX_PROJECT_FILES + 16:
            raise ValueError
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError
            _validate_journal_value(item, depth + 1)
    elif type(value) is list:
        if len(value) > MAX_PROJECT_FILES:
            raise ValueError
        for item in value:
            _validate_journal_value(item, depth + 1)
    elif type(value) not in (str, int):
        raise ValueError


def _decode_journal(raw: bytes) -> dict[str, object]:
    if not raw or len(raw) > _MAX_JOURNAL_BYTES or not raw.endswith(b"\n"):
        raise ValueError
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError
            result[key] = value
        return result
    document = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
    _validate_journal_value(document)
    if type(document) is not dict or set(document) != _JOURNAL_KEYS:
        raise ValueError
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValueError
    scalar_patterns = (
        ("request_id", re.compile(r"[0-9a-f]{32}")),
        ("project_name", _PROJECT), ("service_id", _SERVICE_ID),
        ("pre_head", re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")),
        ("pre_index_tree", re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")),
        ("expected_candidate_digest", re.compile(r"[0-9a-f]{64}")),
    )
    for key, pattern in scalar_patterns:
        value = document[key]
        if type(value) is not str or pattern.fullmatch(value) is None:
            raise ValueError
    if document["phase"] not in JOURNAL_PHASES or document["expected_state"] not in {"managed", "modified", "custom"}:
        raise ValueError
    for identity_name in ("repository_identity", "projects_identity", "session_identity"):
        identity = document[identity_name]
        if (
            type(identity) is not dict or set(identity) != {"device", "inode"}
            or type(identity["device"]) is not int or identity["device"] < 0
            or type(identity["inode"]) is not int or identity["inode"] <= 0
        ):
            raise ValueError
    paths = document["expected_paths"]
    if type(paths) is not list or not paths:
        raise ValueError
    seen = set()
    for record in paths:
        if type(record) is not dict or set(record) != {"path", "hash", "mode"}:
            raise ValueError
        path, digest, mode = record["path"], record["hash"], record["mode"]
        if type(path) is not str:
            raise ValueError
        try:
            validate_project_relative_path(path)
        except ValidationError as exc:
            raise ValueError from exc
        if (
            path.casefold() in seen or type(digest) is not str
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or type(mode) is not str or mode not in {"100644", "100755"}
        ):
            raise ValueError
        seen.add(path.casefold())
    if raw != _encode_journal(document):
        raise ValueError
    return document


def _journal_exists(plan: "PublicationPlan") -> bool:
    try:
        info = os.stat("journal.json", dir_fd=plan._session.session_fd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


@dataclass(frozen=True)
class PublicationPlan:
    project_name: str
    service_id: str
    observing_host: str
    destination: Path
    candidate: Path
    storage_baseline: Path
    inventory: tuple[PlanFile, ...]
    catalog_project_digest: str | None
    desired_configuration_sha256: str
    expected_state: str
    _session: "_OwnedSession" = field(repr=False, compare=False)
    _projects_namespace: "_ProjectsNamespace" = field(repr=False, compare=False)
    _operation_budget: OperationBudget = field(repr=False, compare=False)
    _known_hosts: tuple[tuple[str, tuple[str, ...]], ...] = field(repr=False, compare=False)
    _catalog_authority: "ownership.CatalogAuthoritySnapshot" = field(
        repr=False, compare=False,
    )
    _compose_environment: tuple[tuple[str, str], ...] = field(
        repr=False, compare=False,
    )
    _source_snapshot: "_TreeSnapshot" = field(repr=False, compare=False)
    _candidate_snapshot: "_TreeSnapshot" = field(repr=False, compare=False)
    _destination_snapshot: "_TreeSnapshot | None" = field(repr=False, compare=False)
    _prepared_head: str = field(repr=False, compare=False)
    _prepared_index_tree: str = field(repr=False, compare=False)
    _prepared_status: bytes = field(repr=False, compare=False)
    _action_intent: ActionIntent = field(repr=False, compare=False)
    _reset_guard: "_ResetAncestryGuard | None" = field(
        default=None, repr=False, compare=False,
    )
    _owned_reset_source: "_OwnedResetSource | None" = field(
        default=None, repr=False, compare=False,
    )
    _adoption_evidence: "_RetainedAdoptionEvidence | None" = field(
        default=None, repr=False, compare=False,
    )

    def cleanup(self, reset_completion_check=None) -> None:
        """Remove only this plan's exact retained private session."""
        evidence_guard = (
            self._reset_guard
            if self._reset_guard is not None
            else self._adoption_evidence
        )
        try:
            self._source_snapshot.close()
            self._candidate_snapshot.close()
            if self._destination_snapshot is not None:
                self._destination_snapshot.close()
            self._session.cleanup(
                evidence_guard, self._owned_reset_source,
                reset_completion_check,
            )
        finally:
            try:
                self._projects_namespace.close()
            finally:
                try:
                    if self._owned_reset_source is not None:
                        self._owned_reset_source.close()
                finally:
                    try:
                        if self._reset_guard is not None:
                            self._reset_guard.close()
                    finally:
                        if self._adoption_evidence is not None:
                            self._adoption_evidence.close()


@dataclass(frozen=True)
class CustodyPlan:
    """Ephemeral action wrapper around the existing publication transaction."""

    intent: ActionIntent
    publication: PublicationPlan
    diff_evidence: PrivateDiffEvidence | None = None
    _reset_source_root: Path | None = field(default=None, repr=False, compare=False)

    def cleanup(self) -> None:
        self.publication.cleanup()


def _object_identity(info: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _namespace_identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _ancestry_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
        stat.S_IMODE(info.st_mode), info.st_uid,
    )


def _evidence_identity(info: os.stat_result) -> tuple[int, int, int, int, int, int, int, int, int]:
    return (
        info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
        stat.S_IMODE(info.st_mode), info.st_nlink, info.st_uid, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _read_retained_evidence(descriptor: int, budget: OperationBudget) -> bytes:
    budget.charge_durable_inspection()
    info = os.fstat(descriptor)
    if info.st_size < 1 or info.st_size > _PRIVATE_DIFF_MAX_BYTES:
        raise _action_refused()
    budget.ensure_filesystem_bytes(info.st_size)
    budget.charge_file_operation()
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = info.st_size
    while remaining:
        chunk = os.read(descriptor, min(65536, remaining))
        if not chunk:
            raise _action_refused()
        chunks.append(chunk)
        remaining -= len(chunk)
        budget.charge_filesystem_bytes(len(chunk))
    if os.read(descriptor, 1):
        raise _action_refused()
    return b"".join(chunks)


@dataclass
class _PathChainSnapshot:
    path: Path
    descriptors: tuple[int, ...]
    records: tuple[tuple[int, int, int, int, int], ...]
    closed: bool = False
    directory: bool = False

    @classmethod
    def capture(
        cls, path: Path, budget: OperationBudget | None = None, *, directory: bool = False,
    ) -> "_PathChainSnapshot":
        if type(path) is not _CONCRETE_PATH_TYPE or not path.is_absolute():
            raise _action_refused()
        descriptors: list[int] = []
        try:
            if budget is not None:
                budget.charge_filesystem_entry()
            current = os.open("/", _OPEN_DIRECTORY)
            descriptors.append(current)
            parts = path.parts[1:]
            for index, component in enumerate(parts):
                if budget is not None:
                    budget.charge_filesystem_entry()
                flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
                if directory or index < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                current = os.open(component, flags, dir_fd=current)
                descriptors.append(current)
                info = os.fstat(current)
                if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                    raise _action_refused()
                if stat.S_ISLNK(info.st_mode):
                    raise _action_refused()
            records = tuple(_ancestry_identity(os.fstat(fd)) for fd in descriptors)
            canonical = Path("/").joinpath(*parts)
            if path != canonical or path.resolve(strict=True) != path:
                raise _action_refused()
            return cls(path, tuple(descriptors), records, directory=directory)
        except BaseException:
            for descriptor in reversed(descriptors):
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            raise

    @property
    def root_identity(self) -> tuple[int, int, int]:
        record = self.records[-1]
        return record[0], record[1], record[2]

    def revalidate(self, budget: OperationBudget | None = None) -> None:
        try:
            retained = []
            for descriptor in self.descriptors:
                if budget is not None:
                    budget.charge_durable_inspection()
                retained.append(_ancestry_identity(os.fstat(descriptor)))
            if self.closed or tuple(retained) != self.records:
                raise _action_refused()
            fresh = self.capture(self.path, budget, directory=self.directory)
            try:
                if fresh.records != self.records:
                    raise _action_refused()
            finally:
                fresh.close()
        except PublicationError:
            raise
        except (OSError, ValueError, TypeError) as exc:
            raise _action_refused(exc)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for descriptor in reversed(self.descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


@dataclass
class _ResetAncestryGuard:
    protected: tuple[_PathChainSnapshot, ...]
    forbidden_paths: tuple[Path, ...]
    forbidden: tuple[_PathChainSnapshot, ...]
    evidence_descriptor: int
    evidence_identity: tuple[int, int, int, int, int, int, int, int, int]
    evidence_bytes: bytes
    evidence_sha256: str
    closed: bool = False

    @classmethod
    def capture(
        cls, protected_paths: tuple[Path, ...], forbidden_paths: tuple[Path, ...],
        evidence: PrivateDiffEvidence, budget: OperationBudget | None = None,
    ) -> "_ResetAncestryGuard":
        snapshots: list[_PathChainSnapshot] = []
        try:
            protected_list: list[_PathChainSnapshot] = []
            for path in protected_paths:
                snapshot = _PathChainSnapshot.capture(path, budget)
                protected_list.append(snapshot); snapshots.append(snapshot)
            protected = tuple(protected_list)
            forbidden: list[_PathChainSnapshot] = []
            for path in dict.fromkeys(forbidden_paths):
                if budget is not None:
                    budget.check()
                if not path.exists():
                    continue
                try:
                    snapshot = _PathChainSnapshot.capture(path, budget)
                except FileNotFoundError:
                    continue
                forbidden.append(snapshot); snapshots.append(snapshot)
            if budget is None or len(protected) < 3 or protected[2].path != evidence.path:
                raise _action_refused()
            evidence_descriptor = protected[2].descriptors[-1]
            evidence_info = os.fstat(evidence_descriptor)
            raw = _read_retained_evidence(evidence_descriptor, budget)
            if (
                not stat.S_ISREG(evidence_info.st_mode)
                or stat.S_IMODE(evidence_info.st_mode) != 0o600
                or evidence_info.st_nlink != 1 or evidence_info.st_uid != os.geteuid()
                or hashlib.sha256(raw).hexdigest() != evidence.sha256
                or _object_identity(evidence_info) != evidence.identity
            ):
                raise _action_refused()
            _validate_private_diff_document(raw)
            guard = cls(
                protected, tuple(dict.fromkeys(forbidden_paths)), tuple(forbidden),
                evidence_descriptor, _evidence_identity(evidence_info), raw,
                evidence.sha256,
            )
            guard.revalidate(budget)
            return guard
        except BaseException:
            for snapshot in snapshots:
                snapshot.close()
            raise

    def revalidate(self, budget: OperationBudget | None = None) -> None:
        self.revalidate_cleanup(budget, ())

    def revalidate_cleanup(
        self, budget: OperationBudget | None,
        removed_paths: tuple[Path, ...],
    ) -> None:
        if self.closed or budget is None:
            raise _action_refused()
        before = os.fstat(self.evidence_descriptor)
        raw = _read_retained_evidence(self.evidence_descriptor, budget)
        budget.charge_durable_inspection()
        after = os.fstat(self.evidence_descriptor)
        if (
            _evidence_identity(before) != self.evidence_identity
            or _evidence_identity(after) != self.evidence_identity
            or raw != self.evidence_bytes
            or hashlib.sha256(raw).hexdigest() != self.evidence_sha256
        ):
            raise _action_refused()
        for snapshot in (*self.protected, *self.forbidden):
            removed = any(
                snapshot.path == path or snapshot.path.is_relative_to(path)
                for path in removed_paths
            )
            if removed:
                retained = []
                for descriptor in snapshot.descriptors:
                    if budget is not None:
                        budget.charge_durable_inspection()
                    retained.append(_ancestry_identity(os.fstat(descriptor)))
                if snapshot.closed or tuple(retained) != snapshot.records:
                    raise _action_refused()
            else:
                snapshot.revalidate(budget)
        current_forbidden: list[_PathChainSnapshot] = []
        try:
            for path in self.forbidden_paths:
                if budget is not None:
                    budget.check()
                if not path.exists():
                    continue
                try:
                    current_forbidden.append(_PathChainSnapshot.capture(path, budget))
                except FileNotFoundError:
                    continue
            # The private evidence and reset source roots are the first two
            # protected paths. Files below them intentionally share ancestry.
            protected_roots = tuple(
                snapshot for snapshot in self.protected[:2]
                if not any(
                    snapshot.path == path or snapshot.path.is_relative_to(path)
                    for path in removed_paths
                )
            )
            for protected in protected_roots:
                for forbidden in current_forbidden:
                    if (
                        _overlap(protected.path, forbidden.path)
                        or protected.root_identity == forbidden.root_identity
                    ):
                        raise _action_refused()
        finally:
            for snapshot in current_forbidden:
                snapshot.close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for snapshot in (*self.protected, *self.forbidden):
            snapshot.close()


@dataclass
class _OwnedResetSource:
    path: Path
    parent_fd: int
    parent_identity: tuple[int, int, int]
    root_fd: int
    root_identity: tuple[int, int, int]
    records: dict[str, tuple[bool, tuple[int, ...]]]
    removed_paths: list[Path] = field(default_factory=list)
    closed: bool = False

    @classmethod
    def capture(
        cls, path: Path, budget: OperationBudget,
    ) -> "_OwnedResetSource":
        parent_fd = -1
        root_fd = -1
        try:
            parent_fd = os.open(path.parent, _OPEN_DIRECTORY)
            parent_identity = _namespace_identity(os.fstat(parent_fd))
            named = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            root_identity = _namespace_identity(named)
            root_fd = os.open(path.name, _OPEN_DIRECTORY, dir_fd=parent_fd)
            if _namespace_identity(os.fstat(root_fd)) != root_identity:
                raise _action_refused()
            records: dict[str, tuple[bool, tuple[int, ...]]] = {}
            count = 0

            def walk(directory_fd: int, prefix: tuple[str, ...], depth: int) -> None:
                nonlocal count
                if depth > MAX_PROJECT_DEPTH + 2:
                    raise _action_refused()
                with os.scandir(directory_fd) as entries:
                    names = _bounded_entry_names(
                        entries,
                        local_limit=MAX_PROJECT_OBJECTS + 8 - count,
                        operation_budget=budget,
                    )
                for name in names:
                    count += 1
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    relative = "/".join((*prefix, name))
                    if stat.S_ISDIR(info.st_mode):
                        records[relative] = (True, _namespace_identity(info))
                        child_fd = os.open(name, _OPEN_DIRECTORY, dir_fd=directory_fd)
                        try:
                            if _namespace_identity(os.fstat(child_fd)) != _namespace_identity(info):
                                raise _action_refused()
                            walk(child_fd, (*prefix, name), depth + 1)
                        finally:
                            os.close(child_fd)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        records[relative] = (False, _object_identity(info))
                    else:
                        raise _action_refused()
            walk(root_fd, (), 0)
            return cls(
                path, parent_fd, parent_identity, root_fd, root_identity, records,
            )
        except BaseException:
            if root_fd >= 0:
                os.close(root_fd)
            if parent_fd >= 0:
                os.close(parent_fd)
            raise

    def _revalidate_root(self) -> None:
        if self.closed:
            raise _action_refused()
        if _namespace_identity(os.fstat(self.parent_fd)) != self.parent_identity:
            raise _action_refused()
        if _namespace_identity(os.fstat(self.root_fd)) != self.root_identity:
            raise _action_refused()
        named = os.stat(self.path.name, dir_fd=self.parent_fd, follow_symlinks=False)
        if _namespace_identity(named) != self.root_identity:
            raise _action_refused()

    def remove_exact(
        self, guard: _ResetAncestryGuard, budget: OperationBudget,
        guard_budget: OperationBudget, fault_injector,
    ) -> None:
        self._revalidate_root()
        guard.revalidate_cleanup(guard_budget, tuple(self.removed_paths))
        remaining = set(self.records)

        def children(prefix: str) -> tuple[str, ...]:
            base = prefix + "/" if prefix else ""
            return tuple(sorted(
                path[len(base):] for path in remaining
                if path.startswith(base) and "/" not in path[len(base):]
            ))

        def remove(directory_fd: int, prefix: str) -> None:
            directory_identity = _object_identity(os.fstat(directory_fd))
            with os.scandir(directory_fd) as entries:
                observed = _bounded_entry_names(
                    entries,
                    local_limit=MAX_PROJECT_OBJECTS + 8,
                    operation_budget=budget,
                )
            if _object_identity(os.fstat(directory_fd)) != directory_identity:
                raise _action_refused()
            expected = children(prefix)
            if observed != expected:
                raise _action_refused()
            for name in expected:
                if _object_identity(os.fstat(directory_fd)) != directory_identity:
                    raise _action_refused()
                relative = f"{prefix}/{name}" if prefix else name
                is_directory, identity = self.records[relative]
                before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if fault_injector is not None:
                    fault_injector("before_reset_source_removal_entry", None)
                guard.revalidate_cleanup(guard_budget, tuple(self.removed_paths))
                if is_directory:
                    child_fd = os.open(name, _OPEN_DIRECTORY, dir_fd=directory_fd)
                    try:
                        if _namespace_identity(before) != identity:
                            raise _action_refused()
                        if _namespace_identity(os.fstat(child_fd)) != identity:
                            raise _action_refused()
                        remove(child_fd, relative)
                        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                        if _namespace_identity(current) != _namespace_identity(os.fstat(child_fd)):
                            raise _action_refused()
                    finally:
                        os.close(child_fd)
                    budget.charge_namespace_entry()
                    os.rmdir(name, dir_fd=directory_fd)
                else:
                    if _object_identity(before) != identity:
                        raise _action_refused()
                    descriptor = os.open(
                        name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                        dir_fd=directory_fd,
                    )
                    try:
                        if _object_identity(os.fstat(descriptor)) != identity:
                            raise _action_refused()
                        current = os.stat(
                            name, dir_fd=directory_fd, follow_symlinks=False,
                        )
                        if _object_identity(current) != _object_identity(os.fstat(descriptor)):
                            raise _action_refused()
                        budget.charge_namespace_entry()
                        os.unlink(name, dir_fd=directory_fd)
                    finally:
                        os.close(descriptor)
                remaining.remove(relative)
                directory_identity = _object_identity(os.fstat(directory_fd))
                removed = self.path / relative
                self.removed_paths.append(removed)
                if fault_injector is not None:
                    fault_injector("after_reset_source_removal_entry", None)
                guard.revalidate_cleanup(guard_budget, tuple(self.removed_paths))

        remove(self.root_fd, "")
        if remaining:
            raise _action_refused()
        self._revalidate_root()
        budget.charge_namespace_entry()
        os.rmdir(self.path.name, dir_fd=self.parent_fd)
        self.removed_paths.append(self.path)
        if fault_injector is not None:
            fault_injector("after_reset_source_removal", None)
        guard.revalidate_cleanup(guard_budget, tuple(self.removed_paths))

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        os.close(self.root_fd)
        os.close(self.parent_fd)


def _bounded_entry_names(
    entries, *, local_limit: int,
    operation_budget: OperationBudget | None = None,
) -> tuple[str, ...]:
    names: list[str] = []
    for entry in entries:
        if operation_budget is not None:
            operation_budget.charge_filesystem_entry()
        if len(names) >= local_limit:
            raise ValidationError("publication work budget exhausted")
        name = entry.name
        if type(name) is not str:
            raise ValidationError("publication work budget exhausted")
        names.append(name)
    names.sort()
    return tuple(names)


@dataclass
class _TreeSnapshot:
    root: Path
    root_fd: int
    root_identity: tuple[int, int, int, int, int, int, int]
    records: dict[str, tuple[tuple[int, int, int, int, int, int, int], bytes | None]]
    operation_budget: OperationBudget | None = None

    @classmethod
    def capture(
        cls, root: Path, *, root_descriptor: int | None = None,
        operation_budget: OperationBudget | None = None,
    ) -> "_TreeSnapshot":
        # Run the shared semantic/safety inventory first; this rejects hostile
        # objects, names, modes, content and all inherited v1 bounds.
        inventory_project_files(
            root, root_descriptor=root_descriptor, operation_budget=operation_budget,
        )
        root_fd = (
            os.open(root, _OPEN_DIRECTORY)
            if root_descriptor is None else os.dup(root_descriptor)
        )
        records: dict[str, tuple[tuple[int, int, int, int, int, int, int], bytes | None]] = {}
        object_count = 0
        total_bytes = 0

        def walk(directory_fd: int, prefix: tuple[str, ...], depth: int) -> None:
            nonlocal object_count, total_bytes
            if depth > MAX_PROJECT_DEPTH:
                raise ValidationError("project inventory exceeds v1 bounds")
            with os.scandir(directory_fd) as entries:
                names = _bounded_entry_names(
                    entries,
                    local_limit=MAX_PROJECT_OBJECTS - object_count,
                    operation_budget=operation_budget,
                )
            for name in names:
                if operation_budget is not None:
                    operation_budget.charge_validation_object()
                object_count += 1
                descriptor = os.open(name, _OPEN_FILE, dir_fd=directory_fd)
                try:
                    info = os.fstat(descriptor)
                    relative = "/".join((*prefix, name))
                    if stat.S_ISDIR(info.st_mode):
                        records[relative] = (_object_identity(info), None)
                        walk(descriptor, (*prefix, name), depth + 1)
                    elif stat.S_ISREG(info.st_mode):
                        if operation_budget is not None:
                            operation_budget.charge_file_read(info.st_size)
                        total_bytes += info.st_size
                        if total_bytes > MAX_PROJECT_TOTAL_BYTES:
                            raise ValidationError("project inventory exceeds v1 bounds")
                        chunks: list[bytes] = []
                        remaining = info.st_size
                        while remaining:
                            chunk = os.read(descriptor, min(65536, remaining))
                            if not chunk:
                                raise ValidationError("project object changed during validation")
                            chunks.append(chunk)
                            remaining -= len(chunk)
                        if os.read(descriptor, 1):
                            raise ValidationError("project object changed during validation")
                        content = b"".join(chunks)
                        records[relative] = (_object_identity(info), hashlib.sha256(content).digest())
                    else:
                        raise ValidationError("unsafe project object")
                finally:
                    os.close(descriptor)

        try:
            root_info = os.fstat(root_fd)
            walk(root_fd, (), 0)
            result = cls(
                root, root_fd, _object_identity(root_info), records, operation_budget,
            )
            result.revalidate()
            return result
        except BaseException:
            os.close(root_fd)
            raise

    def revalidate(self) -> None:
        if _object_identity(os.fstat(self.root_fd)) != self.root_identity:
            raise ValidationError("project root changed during validation")
        observed = _TreeSnapshot.capture_once(
            self.root, root_descriptor=self.root_fd,
            operation_budget=self.operation_budget,
        )
        try:
            if observed.root_identity != self.root_identity or observed.records != self.records:
                raise ValidationError("project namespace changed during validation")
        finally:
            observed.close()

    def revalidate_metadata(self) -> None:
        if _object_identity(os.fstat(self.root_fd)) != self.root_identity:
            raise ValidationError("project root changed during validation")
        observed: dict[str, tuple[int, int, int, int, int, int, int]] = {}
        object_count = 0

        def walk(directory_fd: int, prefix: tuple[str, ...], depth: int) -> None:
            nonlocal object_count
            if depth > MAX_PROJECT_DEPTH:
                raise ValidationError("project inventory exceeds v1 bounds")
            with os.scandir(directory_fd) as entries:
                names = _bounded_entry_names(
                    entries,
                    local_limit=MAX_PROJECT_OBJECTS - object_count,
                    operation_budget=self.operation_budget,
                )
            for name in names:
                if self.operation_budget is not None:
                    self.operation_budget.charge_validation_object()
                object_count += 1
                descriptor = os.open(name, _OPEN_FILE, dir_fd=directory_fd)
                try:
                    info = os.fstat(descriptor)
                    relative = "/".join((*prefix, name))
                    observed[relative] = _object_identity(info)
                    if stat.S_ISDIR(info.st_mode):
                        walk(descriptor, (*prefix, name), depth + 1)
                    elif not stat.S_ISREG(info.st_mode):
                        raise ValidationError("unsafe project object")
                finally:
                    os.close(descriptor)

        walk(self.root_fd, (), 0)
        expected = {name: identity for name, (identity, _digest) in self.records.items()}
        if observed != expected:
            raise ValidationError("project namespace changed during validation")

    @classmethod
    def capture_once(
        cls, root: Path, *, root_descriptor: int | None = None,
        operation_budget: OperationBudget | None = None,
    ) -> "_TreeSnapshot":
        # Avoid recursive semantic validation when revalidating an established
        # snapshot while retaining the same descriptor-relative walk.
        root_fd = (
            os.open(root, _OPEN_DIRECTORY)
            if root_descriptor is None else os.dup(root_descriptor)
        )
        records: dict[str, tuple[tuple[int, int, int, int, int, int, int], bytes | None]] = {}
        object_count = 0
        total_bytes = 0

        def walk(directory_fd: int, prefix: tuple[str, ...], depth: int) -> None:
            nonlocal object_count, total_bytes
            if depth > MAX_PROJECT_DEPTH:
                raise ValidationError("project inventory exceeds v1 bounds")
            with os.scandir(directory_fd) as entries:
                names = _bounded_entry_names(
                    entries,
                    local_limit=MAX_PROJECT_OBJECTS - object_count,
                    operation_budget=operation_budget,
                )
            for name in names:
                if operation_budget is not None:
                    operation_budget.charge_validation_object()
                object_count += 1
                if object_count > MAX_PROJECT_OBJECTS:
                    raise ValidationError("project object limit exceeded")
                descriptor = os.open(name, _OPEN_FILE, dir_fd=directory_fd)
                try:
                    info = os.fstat(descriptor)
                    relative = "/".join((*prefix, name))
                    if stat.S_ISDIR(info.st_mode):
                        records[relative] = (_object_identity(info), None)
                        walk(descriptor, (*prefix, name), depth + 1)
                    elif stat.S_ISREG(info.st_mode):
                        if operation_budget is not None:
                            operation_budget.charge_file_read(info.st_size)
                        total_bytes += info.st_size
                        if total_bytes > MAX_PROJECT_TOTAL_BYTES:
                            raise ValidationError("project inventory exceeds v1 bounds")
                        content = b""
                        while len(content) < info.st_size:
                            chunk = os.read(descriptor, min(65536, info.st_size - len(content)))
                            if not chunk:
                                raise ValidationError("project object changed during validation")
                            content += chunk
                        if os.read(descriptor, 1):
                            raise ValidationError("project object changed during validation")
                        records[relative] = (_object_identity(info), hashlib.sha256(content).digest())
                    else:
                        raise ValidationError("unsafe project object")
                finally:
                    os.close(descriptor)
        try:
            root_identity = _object_identity(os.fstat(root_fd))
            walk(root_fd, (), 0)
            return cls(root, root_fd, root_identity, records, operation_budget)
        except BaseException:
            os.close(root_fd)
            raise

    def close(self) -> None:
        if self.root_fd >= 0:
            os.close(self.root_fd)
            self.root_fd = -1

    def same_objects_and_content(self, other: "_TreeSnapshot") -> bool:
        if _namespace_identity_from_tuple(self.root_identity) != _namespace_identity_from_tuple(other.root_identity):
            return False
        if set(self.records) != set(other.records):
            return False
        for name, (identity, digest) in self.records.items():
            other_identity, other_digest = other.records[name]
            if (
                _namespace_identity_from_tuple(identity) != _namespace_identity_from_tuple(other_identity)
                or digest != other_digest
            ):
                return False
        return True


def _namespace_identity_from_tuple(
    identity: tuple[int, int, int, int, int, int, int]
) -> tuple[int, int, int]:
    return identity[0], identity[1], stat.S_IFMT(identity[2])


@dataclass
class _TransactionRoot:
    path: Path
    descriptor: int
    identity: tuple[int, int, int, int, int]
    closed: bool = False
    borrowed: bool = False

    @staticmethod
    def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
        return (
            info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
            stat.S_IMODE(info.st_mode), info.st_uid,
        )

    @classmethod
    def open(cls, path: Path, authority: "_TransactionRoot | None" = None) -> "_TransactionRoot":
        # Duplicate the backend's held lock description, never reacquire it.
        # Standalone publication/recovery retain their existing locking.
        if authority is not None:
            authority.revalidate()
            if authority.path != path:
                raise PublicationError("publication preparation refused")
        descriptor = os.open(path, _OPEN_DIRECTORY) if authority is None else os.dup(authority.descriptor)
        try:
            if authority is None:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(descriptor)
            identity = cls._identity(info)
            if (
                identity[2] != stat.S_IFDIR
                or identity[3] != 0o700
                or identity[4] != os.geteuid()
            ):
                raise PublicationError("publication preparation refused")
            root = cls(path, descriptor, identity, borrowed=authority is not None)
            root.revalidate()
            return root
        except BaseException:
            os.close(descriptor)
            raise

    def revalidate(self) -> None:
        if self.closed:
            raise PublicationError("publication preparation refused")
        retained_identity = self._identity(os.fstat(self.descriptor))
        try:
            named = os.stat(self.path, follow_symlinks=False)
        except OSError as exc:
            raise PublicationError("publication preparation refused") from exc
        named_identity = self._identity(named)
        if retained_identity != self.identity or named_identity != self.identity:
            raise PublicationError("publication preparation refused")

    def close(self) -> None:
        if not self.closed:
            os.close(self.descriptor)
            self.closed = True


@dataclass
class _ProjectsNamespace:
    repository: Path
    repository_fd: int
    repository_identity: tuple[int, int, int, int]
    projects_fd: int
    projects_identity: tuple[int, int, int, int]
    children: dict[str, tuple[int, int, int, int]]
    operation_budget: OperationBudget
    closed: bool = False

    @staticmethod
    def _identity(info: os.stat_result) -> tuple[int, int, int, int]:
        return (
            info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
            stat.S_IMODE(info.st_mode),
        )

    @classmethod
    def open(
        cls, repository: Path, operation_budget: OperationBudget,
    ) -> "_ProjectsNamespace":
        repository_fd = os.open(repository, _OPEN_DIRECTORY)
        projects_fd = -1
        try:
            repository_identity = cls._identity(os.fstat(repository_fd))
            if cls._identity(os.stat(repository, follow_symlinks=False)) != repository_identity:
                raise PublicationError("publication preparation refused")
            named_projects = os.stat(
                "projects", dir_fd=repository_fd, follow_symlinks=False,
            )
            projects_fd = os.open("projects", _OPEN_DIRECTORY, dir_fd=repository_fd)
            projects_identity = cls._identity(os.fstat(projects_fd))
            if cls._identity(named_projects) != projects_identity:
                raise PublicationError("publication preparation refused")
            namespace = cls(
                repository, repository_fd, repository_identity,
                projects_fd, projects_identity, {}, operation_budget,
            )
            namespace.children = namespace._capture_children()
            namespace._validate_casefold(namespace.children)
            namespace._revalidate_paths()
            return namespace
        except BaseException:
            if projects_fd >= 0:
                os.close(projects_fd)
            os.close(repository_fd)
            raise

    @staticmethod
    def _validate_casefold(children: Mapping[str, object]) -> None:
        if len({name.casefold() for name in children}) != len(children):
            raise PublicationError("publication preparation refused")

    def _capture_children(self) -> dict[str, tuple[int, int, int, int]]:
        with os.scandir(self.projects_fd) as entries:
            names = _bounded_entry_names(
                entries, local_limit=MAX_SIBLING_PROJECTS + 1,
                operation_budget=self.operation_budget,
            )
        result: dict[str, tuple[int, int, int, int]] = {}
        for name in names:
            try:
                observed = os.stat(
                    name, dir_fd=self.projects_fd, follow_symlinks=False,
                )
            except OSError as exc:
                raise PublicationError("publication preparation refused") from exc
            identity = self._identity(observed)
            if identity[2] != stat.S_IFDIR:
                raise PublicationError("publication preparation refused")
            result[name] = identity
        return result

    def _revalidate_paths(self) -> None:
        if self.closed:
            raise PublicationError("publication preparation refused")
        if self._identity(os.fstat(self.repository_fd)) != self.repository_identity:
            raise PublicationError("publication preparation refused")
        if self._identity(os.fstat(self.projects_fd)) != self.projects_identity:
            raise PublicationError("publication preparation refused")
        try:
            named_repository = os.stat(self.repository, follow_symlinks=False)
            named_projects = os.stat(
                "projects", dir_fd=self.repository_fd, follow_symlinks=False,
            )
            visible_projects = os.stat(
                self.repository / "projects", follow_symlinks=False,
            )
        except OSError as exc:
            raise PublicationError("publication preparation refused") from exc
        if (
            self._identity(named_repository) != self.repository_identity
            or self._identity(named_projects) != self.projects_identity
            or self._identity(visible_projects) != self.projects_identity
        ):
            raise PublicationError("publication preparation refused")

    def open_child(self, name: str) -> int:
        expected = self.children.get(name)
        if expected is None:
            raise PublicationError("publication preparation refused")
        descriptor = os.open(name, _OPEN_DIRECTORY, dir_fd=self.projects_fd)
        if self._identity(os.fstat(descriptor)) != expected:
            os.close(descriptor)
            raise PublicationError("publication preparation refused")
        return descriptor

    def revalidate(self) -> None:
        self._revalidate_paths()
        observed = self._capture_children()
        self._validate_casefold(observed)
        if observed != self.children:
            raise PublicationError("publication preparation refused")

    def close(self) -> None:
        if not self.closed:
            os.close(self.projects_fd)
            os.close(self.repository_fd)
            self.closed = True


class _EvidenceGuard(Protocol):
    def revalidate_cleanup(
        self, budget: OperationBudget, removed_paths: tuple[Path, ...],
    ) -> None: ...


@dataclass
class _OwnedSession:
    root: _TransactionRoot
    name: str
    session_fd: int
    session_identity: tuple[int, int, int]
    operation_budget: OperationBudget
    cleanup_hook: object = None
    cleanup_removal_hook: object = None
    cleanup_after_remove_hook: object = None
    fault_injector: object = None
    closed: bool = False
    completed: bool = False

    @property
    def path(self) -> Path:
        return self.root.path / self.name

    @classmethod
    def create(
        cls, root: _TransactionRoot, operation_budget: OperationBudget,
        cleanup_hook=None, cleanup_removal_hook=None,
        cleanup_after_remove_hook=None,
    ) -> "_OwnedSession":
        root.revalidate()
        for _ in range(16):
            name = "publication-" + secrets.token_hex(16)
            try:
                operation_budget.charge_namespace_entry()
                os.mkdir(name, mode=0o700, dir_fd=root.descriptor)
            except FileExistsError:
                continue
            session_fd = -1
            expected: tuple[int, int, int] | None = None
            try:
                named = os.stat(name, dir_fd=root.descriptor, follow_symlinks=False)
                expected = _namespace_identity(named)
                session_fd = os.open(name, _OPEN_DIRECTORY, dir_fd=root.descriptor)
                if _namespace_identity(os.fstat(session_fd)) != expected:
                    raise PublicationRecoveryRequired(name)
                operation_budget.charge_durable_inspection()
                os.fchmod(session_fd, 0o700)
                return cls(
                    root, name, session_fd, expected, operation_budget, cleanup_hook,
                    cleanup_removal_hook, cleanup_after_remove_hook,
                )
            except BaseException:
                if session_fd >= 0:
                    os.close(session_fd)
                try:
                    current = os.stat(name, dir_fd=root.descriptor, follow_symlinks=False)
                    if expected is not None and _namespace_identity(current) == expected:
                        os.rmdir(name, dir_fd=root.descriptor)
                except OSError:
                    pass
                raise
        raise PublicationError("publication preparation refused")

    def _quarantine(
        self, operation_budget: OperationBudget,
        evidence_guard: _EvidenceGuard | None = None,
        reset_source: _OwnedResetSource | None = None,
    ) -> None:
        def revalidate_evidence() -> None:
            if evidence_guard is not None:
                try:
                    evidence_guard.revalidate_cleanup(
                        self.operation_budget,
                        () if reset_source is None else tuple(reset_source.removed_paths),
                    )
                except (PublicationError, ValidationError, OSError, ValueError, TypeError):
                    pass
        if self.fault_injector is not None:
            self.fault_injector("before_private_quarantine", None)
        revalidate_evidence()
        count = 0
        def make_read_only(directory_fd: int) -> None:
            nonlocal count
            with os.scandir(directory_fd) as entries:
                names = _bounded_entry_names(
                    entries,
                    local_limit=MAX_PROJECT_OBJECTS + 8 - count,
                    operation_budget=operation_budget,
                )
            for name in names:
                count += 1
                try:
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(name, _OPEN_DIRECTORY, dir_fd=directory_fd)
                        try:
                            make_read_only(child)
                            operation_budget.charge_durable_inspection()
                            os.fchmod(child, 0o500)
                            revalidate_evidence()
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(info.st_mode):
                        child = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory_fd)
                        try:
                            operation_budget.charge_durable_inspection()
                            os.fchmod(child, 0o600 if name == "journal.json" else 0o400)
                            revalidate_evidence()
                        finally:
                            os.close(child)
                except OSError:
                    continue
        incomplete = False
        try:
            try:
                make_read_only(self.session_fd)
            except (OSError, ValidationError):
                incomplete = True
            operation_budget.charge_durable_inspection()
            os.fchmod(self.session_fd, 0o400 if incomplete else 0o500)
            revalidate_evidence()
        except (OSError, ValidationError):
            try:
                os.fchmod(self.session_fd, 0o400)
                revalidate_evidence()
            except OSError:
                pass
        if self.fault_injector is not None:
            self.fault_injector("after_private_quarantine", None)
        revalidate_evidence()

    def _close(self) -> None:
        if not self.closed:
            os.close(self.session_fd)
            self.root.close()
            self.closed = True

    def cleanup(
        self, evidence_guard: _EvidenceGuard | None = None,
        reset_source: _OwnedResetSource | None = None,
        reset_completion_check=None,
    ) -> None:
        if self.closed:
            raise PublicationRecoveryRequired(self.name)
        if reset_source is not None and type(evidence_guard) is not _ResetAncestryGuard:
            raise PublicationRecoveryRequired(self.name)
        cleanup_budget = (
            OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS)
            if self.operation_budget.exhausted() else self.operation_budget
        )
        root_replaced = False
        abnormal: BaseException | None = None
        completed = False
        guard_budget = self.operation_budget
        def revalidate_evidence() -> None:
            if evidence_guard is not None:
                evidence_guard.revalidate_cleanup(
                    guard_budget,
                    () if reset_source is None else tuple(reset_source.removed_paths),
                )
        try:
            if self.fault_injector is not None:
                self.fault_injector("before_private_cleanup", None)
            revalidate_evidence()
            if self.cleanup_hook is not None:
                try:
                    self.cleanup_hook(self.path)
                except BaseException as exc:
                    abnormal = exc
            revalidate_evidence()
            if self.root._identity(os.fstat(self.root.descriptor)) != self.root.identity:
                raise PublicationRecoveryRequired(self.name)
            try:
                self.root.revalidate()
            except PublicationError:
                root_replaced = True
            try:
                named = os.stat(self.name, dir_fd=self.root.descriptor, follow_symlinks=False)
            except OSError as exc:
                raise PublicationRecoveryRequired(self.name) from exc
            if _namespace_identity(named) != self.session_identity:
                raise PublicationRecoveryRequired(self.name)

            evidence_journal_present = False
            if evidence_guard is not None:
                try:
                    journal_info = os.stat(
                        "journal.json", dir_fd=self.session_fd,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    pass
                else:
                    if not stat.S_ISREG(journal_info.st_mode):
                        raise PublicationRecoveryRequired(self.name)
                    evidence_journal_present = True
                    if reset_completion_check is None:
                        raise PublicationRecoveryRequired(self.name)

            if reset_source is not None:
                reset_source.remove_exact(
                    evidence_guard, cleanup_budget, guard_budget, self.fault_injector,
                )
                revalidate_evidence()

            count = 0
            def remove_children(directory_fd: int, *, journal_root: bool = False) -> None:
                nonlocal count, abnormal
                cleanup_budget.charge_durable_inspection()
                os.fchmod(directory_fd, 0o700)
                with os.scandir(directory_fd) as entries:
                    names = _bounded_entry_names(
                        entries,
                        local_limit=MAX_PROJECT_OBJECTS + 8 - count,
                        operation_budget=cleanup_budget,
                    )
                if journal_root and "journal.json" in names:
                    without_journal = tuple(name for name in names if name != "journal.json")
                    names = (
                        without_journal if evidence_guard is not None
                        else without_journal + ("journal.json",)
                    )
                for name in names:
                    if self.cleanup_removal_hook is not None:
                        try:
                            self.cleanup_removal_hook()
                        except BaseException as exc:
                            if abnormal is None:
                                abnormal = exc
                    revalidate_evidence()
                    count += 1
                    before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if stat.S_ISDIR(before.st_mode):
                        child_fd = os.open(name, _OPEN_DIRECTORY, dir_fd=directory_fd)
                        try:
                            if _namespace_identity(os.fstat(child_fd)) != _namespace_identity(before):
                                raise PublicationRecoveryRequired(self.name)
                            remove_children(child_fd)
                            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                            if _namespace_identity(current) != _namespace_identity(os.fstat(child_fd)):
                                raise PublicationRecoveryRequired(self.name)
                        finally:
                            os.close(child_fd)
                        cleanup_budget.charge_namespace_entry()
                        os.rmdir(name, dir_fd=directory_fd)
                    else:
                        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                        if _object_identity(current) != _object_identity(before):
                            raise PublicationRecoveryRequired(self.name)
                        cleanup_budget.charge_namespace_entry()
                        if journal_root and name == "journal.json" and self.fault_injector is not None:
                            self.fault_injector("before_journal_cleanup_unlink", None)
                        os.unlink(name, dir_fd=directory_fd)
                        if journal_root and name == "journal.json" and self.fault_injector is not None:
                            self.fault_injector("after_journal_cleanup_unlink", None)
                    revalidate_evidence()

            remove_children(self.session_fd, journal_root=True)
            cleanup_budget.charge_durable_inspection()
            if self.fault_injector is not None:
                self.fault_injector("before_journal_cleanup_dir_fsync", None)
            revalidate_evidence()
            os.fsync(self.session_fd)
            if self.fault_injector is not None:
                self.fault_injector("after_journal_cleanup_dir_fsync", None)
            revalidate_evidence()
            if evidence_guard is not None and evidence_journal_present:
                if self.fault_injector is not None:
                    self.fault_injector("after_private_cleanup", None)
                revalidate_evidence()
                marker_name = self.name + ".journal"
                journal_fd = os.open(
                    "journal.json", os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                    dir_fd=self.session_fd,
                )
                try:
                    journal = os.stat(
                        "journal.json", dir_fd=self.session_fd, follow_symlinks=False,
                    )
                    journal_identity = _object_identity(journal)
                    if _object_identity(os.fstat(journal_fd)) != journal_identity:
                        raise PublicationRecoveryRequired(self.name)
                    cleanup_budget.charge_namespace_entry()
                    _renameat2(
                        self.session_fd, "journal.json",
                        self.root.descriptor, marker_name, _RENAME_NOREPLACE,
                    )
                    moved_journal = os.stat(
                        marker_name, dir_fd=self.root.descriptor, follow_symlinks=False,
                    )
                    journal_identity = _object_identity(os.fstat(journal_fd))
                    if _object_identity(moved_journal) != journal_identity:
                        raise PublicationRecoveryRequired(self.name)
                    cleanup_budget.charge_durable_inspection()
                    os.fsync(self.session_fd)
                    cleanup_budget.charge_durable_inspection()
                    os.fsync(self.root.descriptor)
                    current = os.stat(
                        self.name, dir_fd=self.root.descriptor, follow_symlinks=False,
                    )
                    if _namespace_identity(current) != _namespace_identity(os.fstat(self.session_fd)):
                        raise PublicationRecoveryRequired(self.name)
                    cleanup_budget.charge_namespace_entry()
                    os.rmdir(self.name, dir_fd=self.root.descriptor)
                    cleanup_budget.charge_durable_inspection()
                    if self.fault_injector is not None:
                        self.fault_injector("before_journal_cleanup_dir_fsync", None)
                    revalidate_evidence()
                    os.fsync(self.root.descriptor)
                    if self.fault_injector is not None:
                        self.fault_injector("after_journal_cleanup_dir_fsync", None)
                    revalidate_evidence()
                    if self.cleanup_after_remove_hook is not None:
                        self.cleanup_after_remove_hook()
                    revalidate_evidence()
                    self.root.revalidate()
                    revalidate_evidence()
                    with os.scandir(self.root.descriptor) as entries:
                        final_names = _bounded_entry_names(
                            entries, local_limit=2,
                            operation_budget=cleanup_budget,
                        )
                    if final_names != (marker_name,):
                        raise PublicationRecoveryRequired(self.name)
                    if abnormal is not None:
                        raise PublicationRecoveryRequired(self.name) from abnormal
                    if self.fault_injector is not None:
                        self.fault_injector("before_journal_cleanup_unlink", None)
                    revalidate_evidence()
                    reset_completion_check()
                    current_journal = os.stat(
                        marker_name, dir_fd=self.root.descriptor, follow_symlinks=False,
                    )
                    if (
                        _object_identity(current_journal) != journal_identity
                        or _object_identity(os.fstat(journal_fd)) != journal_identity
                    ):
                        raise PublicationRecoveryRequired(self.name)
                    cleanup_budget.charge_namespace_entry()
                    os.unlink(marker_name, dir_fd=self.root.descriptor)
                    cleanup_budget.charge_durable_inspection()
                    os.fsync(self.root.descriptor)
                    completed = True
                    self.completed = True
                    if self.fault_injector is not None:
                        try:
                            self.fault_injector("after_journal_cleanup_unlink", None)
                        except (KeyboardInterrupt, SystemExit):
                            raise
                        except Exception:
                            # Test-only failures after the durable linearization point
                            # cannot turn a completed transaction into recovery state.
                            pass
                    return
                finally:
                    os.close(journal_fd)
            if evidence_guard is not None:
                try:
                    os.stat("journal.json", dir_fd=self.session_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise PublicationRecoveryRequired(self.name)
            current = os.stat(self.name, dir_fd=self.root.descriptor, follow_symlinks=False)
            retained = os.fstat(self.session_fd)
            if _namespace_identity(current) != _namespace_identity(retained):
                raise PublicationRecoveryRequired(self.name)
            cleanup_budget.charge_namespace_entry()
            os.rmdir(self.name, dir_fd=self.root.descriptor)
            revalidate_evidence()
            cleanup_budget.charge_durable_inspection()
            os.fsync(self.root.descriptor)
            if self.cleanup_after_remove_hook is not None:
                try:
                    self.cleanup_after_remove_hook()
                except BaseException as exc:
                    if abnormal is None:
                        abnormal = exc
            revalidate_evidence()
            try:
                self.root.revalidate()
            except PublicationError:
                root_replaced = True
            if root_replaced:
                raise PublicationRecoveryRequired(self.name)
            if evidence_guard is None and self.fault_injector is not None:
                self.fault_injector("after_private_cleanup", None)
            revalidate_evidence()
            if abnormal is not None:
                raise PublicationRecoveryRequired(self.name) from abnormal
        except PublicationRecoveryRequired as recovery:
            if completed:
                raise
            self._quarantine(
                OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS),
                evidence_guard, reset_source,
            )
            if abnormal is not None:
                raise recovery from abnormal
            raise
        except (OSError, ValueError) as exc:
            if completed:
                raise
            self._quarantine(
                OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS),
                evidence_guard, reset_source,
            )
            raise PublicationRecoveryRequired(self.name) from exc
        except BaseException as exc:
            if completed:
                raise
            self._quarantine(
                OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS),
                evidence_guard, reset_source,
            )
            raise PublicationRecoveryRequired(self.name) from exc
        finally:
            self._close()



def _load_arcane_module(filename: str, module_name: str):
    path = Path(__file__).resolve().parents[1] / "platform" / "arcane" / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


safe_copy = _load_arcane_module("safe_copy.py", "wildstone_publication_safe_copy")
compose_bind_guard = _load_arcane_module(
    "compose_bind_guard.py", "wildstone_publication_compose_bind_guard"
)
ownership = _load_arcane_module("ownership.py", "wildstone_publication_ownership")


def _canonical_path(value: object, *, directory: bool) -> Path:
    if type(value) is str:
        spelling = value
    elif type(value) is _CONCRETE_PATH_TYPE:
        spelling = str(value)
    else:
        raise PublicationError("publication preparation refused")
    path = Path(spelling)
    if (
        path.as_posix() != spelling
        or unicodedata.normalize("NFC", spelling) != spelling
        or any(part in {".", ".."} for part in path.parts)
        or any(ord(character) < 32 or ord(character) == 127 for character in spelling)
    ):
        raise PublicationError("publication preparation refused")
    try:
        resolved = path.resolve(strict=True)
        metadata = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise PublicationError("publication preparation refused") from exc
    if resolved != path or (directory and not stat.S_ISDIR(metadata.st_mode)):
        raise PublicationError("publication preparation refused")
    if not directory and not stat.S_ISREG(metadata.st_mode):
        raise PublicationError("publication preparation refused")
    return path


def _overlap(left: Path, right: Path) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def _validate_request(
    request: PublicationRequest, operation_budget: OperationBudget,
    lock_authority: _TransactionRoot | None = None,
) -> tuple[Path, Path, _ProjectsNamespace, _TransactionRoot, Path]:
    if type(request) is not PublicationRequest:
        raise PublicationError("publication preparation refused")
    if (
        type(request.project_name) is not str
        or _PROJECT.fullmatch(request.project_name) is None
        or request.project_name == "managed"
        or type(request.service_id) is not str
        or _SERVICE_ID.fullmatch(request.service_id) is None
        or type(request.observing_host) is not str
        or _HOST_ID.fullmatch(request.observing_host) is None
        or type(request.known_hosts) is not dict
        or request.observing_host not in request.known_hosts
        or request.project_name not in request.known_hosts[request.observing_host]
        or (request.catalog_ref is not None and type(request.catalog_ref) is not CatalogReference)
    ):
        raise PublicationError("publication preparation refused")
    source = _canonical_path(request.source_directory, directory=True)
    allowlist = _canonical_path(request.allowlist, directory=False)
    repository = _canonical_path(request.repository_root, directory=True)
    transaction = _canonical_path(request.transaction_root, directory=True)
    projects_namespace: _ProjectsNamespace | None = None
    transaction_root: _TransactionRoot | None = None
    try:
        transaction_root = _TransactionRoot.open(transaction, lock_authority)
        projects_namespace = _ProjectsNamespace.open(repository, operation_budget)
        destination = repository / "projects" / request.project_name
        for left, right in (
            (source, repository), (source, transaction), (transaction, repository),
            (allowlist, source), (allowlist, transaction),
        ):
            if _overlap(left, right):
                raise PublicationError("publication preparation refused")
        transaction_root.revalidate()
        return source, allowlist, projects_namespace, transaction_root, destination
    except OSError as exc:
        if transaction_root is not None:
            transaction_root.close()
        if projects_namespace is not None:
            projects_namespace.close()
        raise PublicationError("publication preparation refused") from exc
    except BaseException:
        if transaction_root is not None:
            transaction_root.close()
        if projects_namespace is not None:
            projects_namespace.close()
        raise


def _load_catalog_authority(
    request: PublicationRequest, operation_budget: OperationBudget,
) -> "ownership.CatalogAuthoritySnapshot":
    catalog_path = _canonical_path(request.catalog_path, directory=False)
    catalog_root = _canonical_path(request.catalog_source_root, directory=True)
    try:
        return ownership.CatalogAuthoritySnapshot.capture(
            catalog_path, catalog_root, operation_budget,
        )
    except ownership.OwnershipError as exc:
        raise PublicationError("publication preparation refused") from exc


def _bounded_existing_projects(
    namespace: _ProjectsNamespace, project_name: str, service_id: str,
    known_hosts: Mapping[str, object],
    operation_budget: OperationBudget,
) -> None:
    names = sorted(namespace.children)
    if len(names) - int(project_name in namespace.children) > MAX_SIBLING_PROJECTS:
        raise PublicationError("publication preparation refused")
    for _name in names:
        operation_budget.charge_validation_object()
        operation_budget.charge_filesystem_entry()
    if any(_PROJECT.fullmatch(name) is None or name == "managed" for name in names):
        raise PublicationError("publication preparation refused")
    retained: list[tuple[int, _TreeSnapshot]] = []
    try:
        for name in names:
            existing = namespace.repository / "projects" / name
            child_fd = -1
            snapshot: _TreeSnapshot | None = None
            try:
                child_fd = namespace.open_child(name)
                snapshot = _TreeSnapshot.capture(
                    existing, root_descriptor=child_fd,
                    operation_budget=operation_budget,
                )
                inventory = inventory_project_files(
                    existing, root_descriptor=child_fd,
                    operation_budget=operation_budget,
                )
                snapshot.revalidate()
                metadata_files = [
                    item for item in inventory if item.path == "project.metadata.json"
                ]
                if len(metadata_files) != 1:
                    raise ValidationError("project metadata is missing")
                document = load_bounded_json(metadata_files[0].content)
            except (OSError, ValidationError) as exc:
                if snapshot is not None:
                    snapshot.close()
                if child_fd >= 0:
                    os.close(child_fd)
                raise PublicationError("publication preparation refused") from exc
            except BaseException:
                if snapshot is not None:
                    snapshot.close()
                if child_fd >= 0:
                    os.close(child_fd)
                raise
            retained.append((child_fd, snapshot))
            child_fd = -1
            snapshot = None
            if not isinstance(document, dict):
                raise PublicationError("publication preparation refused")
            other_service = document.get("service_id")
            if name == project_name:
                if other_service != service_id:
                    raise PublicationError("publication preparation refused")
            elif other_service == service_id:
                raise PublicationError("publication preparation refused")
        for _child_fd, snapshot in reversed(retained):
            snapshot.revalidate()
        for _child_fd, snapshot in retained:
            snapshot.revalidate_metadata()
    except (OSError, ValidationError) as exc:
        raise PublicationError("publication preparation refused") from exc
    finally:
        for child_fd, snapshot in reversed(retained):
            snapshot.close()
            os.close(child_fd)


def _canonical_compose_model(
    candidate: Path, destination: Path, *, directory_fds: tuple[int, ...] = (),
    environment: dict[str, str] | None = None,
    operation_budget: OperationBudget | None = None,
) -> bytes:
    try:
        model = compose_bind_guard.render(
            candidate / "compose.yaml", candidate, destination, raw_paths=False,
            environment=environment, directory_fds=directory_fds,
            operation_budget=operation_budget,
        )
        return (
            json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
    except (compose_bind_guard.GuardError, OSError, TypeError, ValueError) as exc:
        raise PublicationError("publication preparation refused") from exc


def _make_read_only(
    root: Path, root_descriptor: int, snapshot: _TreeSnapshot,
) -> tuple[tuple[PlanFile, ...], _TreeSnapshot]:
    files = inventory_project_files(
        root, root_descriptor=root_descriptor,
        operation_budget=snapshot.operation_budget,
    )
    result: list[PlanFile] = []
    sealed_records: dict[
        str, tuple[tuple[int, int, int, int, int, int, int], bytes | None]
    ] = {}

    def open_relative(relative: str, *, directory: bool) -> int:
        descriptor = os.dup(root_descriptor)
        try:
            components = relative.split("/")
            for index, component in enumerate(components):
                flags = _OPEN_DIRECTORY if index < len(components) - 1 or directory else _OPEN_FILE
                child = os.open(component, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    for item in files:
        descriptor = open_relative(item.path, directory=False)
        try:
            expected_identity, expected_digest = snapshot.records[item.path]
            observed = os.fstat(descriptor)
            if _object_identity(observed) != expected_identity:
                raise ValidationError("project object changed during validation")
            if snapshot.operation_budget is not None:
                snapshot.operation_budget.charge_file_operation()
                snapshot.operation_budget.ensure_filesystem_bytes(observed.st_size)
            content = b""
            while len(content) < observed.st_size:
                chunk = os.read(descriptor, min(65536, observed.st_size - len(content)))
                if not chunk:
                    raise ValidationError("project object changed during validation")
                if snapshot.operation_budget is not None:
                    snapshot.operation_budget.charge_filesystem_bytes(len(chunk))
                content += chunk
            if os.read(descriptor, 1) or hashlib.sha256(content).digest() != expected_digest:
                raise ValidationError("project object changed during validation")
            if snapshot.operation_budget is not None:
                snapshot.operation_budget.charge_durable_inspection()
            os.fchmod(descriptor, 0o400)
            sealed_records[item.path] = (
                _object_identity(os.fstat(descriptor)), expected_digest,
            )
        finally:
            os.close(descriptor)
        result.append(PlanFile(item.path, item.executable, item.content, 0o400))

    directories = [
        relative for relative, (_, digest) in snapshot.records.items() if digest is None
    ]
    for relative in sorted(directories, key=lambda value: value.count("/"), reverse=True):
        descriptor = open_relative(relative, directory=True)
        try:
            expected_identity, _ = snapshot.records[relative]
            if _object_identity(os.fstat(descriptor)) != expected_identity:
                raise ValidationError("project object changed during validation")
            if snapshot.operation_budget is not None:
                snapshot.operation_budget.charge_durable_inspection()
            os.fchmod(descriptor, 0o500)
            sealed_records[relative] = (_object_identity(os.fstat(descriptor)), None)
        finally:
            os.close(descriptor)
    if _object_identity(os.fstat(root_descriptor)) != snapshot.root_identity:
        raise ValidationError("project root changed during validation")
    if snapshot.operation_budget is not None:
        snapshot.operation_budget.charge_durable_inspection()
    os.fchmod(root_descriptor, 0o500)
    sealed = _TreeSnapshot(
        root, os.dup(root_descriptor), _object_identity(os.fstat(root_descriptor)),
        sealed_records, snapshot.operation_budget,
    )
    try:
        sealed.revalidate()
    except BaseException:
        sealed.close()
        raise
    return tuple(result), sealed


def _process_group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
        return True
    except ProcessLookupError:
        return False


def _signal_owned_process_group(process_group: int, signal_number: int) -> bool:
    """Signal the retained child group, confirming any reported absence."""
    try:
        os.killpg(process_group, signal_number)
        return True
    except ProcessLookupError:
        if _process_group_exists(process_group):
            os.killpg(process_group, signal_number)
            return True
        return False


def _retire_process_group(
    process: subprocess.Popen[bytes], process_group: int,
) -> None:
    """Retire an owned group before reaping its retained leader."""
    _signal_owned_process_group(process_group, signal.SIGTERM)
    deadline = time.monotonic() + 0.1
    while time.monotonic() < deadline:
        if not _process_group_exists(process_group):
            break
        time.sleep(0.005)
    _signal_owned_process_group(process_group, signal.SIGKILL)

    # Popen.wait is deliberately last: retaining the leader prevents its PID and
    # process-group ID from being reused while descendants are being retired.
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        _signal_owned_process_group(process_group, signal.SIGKILL)
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass


def _run_git_process(
    command: tuple[str, ...] | list[str], pass_fds: tuple[int, ...],
    environment: dict[str, str], budget: OperationBudget, *,
    read_chunk: Callable[[int, int], bytes] | None = None,
    input_bytes: bytes | None = None,
) -> bytes:
    """Compatibility wrapper retaining Git accounting and historical behavior."""
    return _run_bounded_process(command, pass_fds, environment, budget,
        read_chunk=read_chunk, input_bytes=input_bytes)


def _run_bounded_process(
    command: tuple[str, ...] | list[str], pass_fds: tuple[int, ...],
    environment: dict[str, str], budget: OperationBudget, *,
    read_chunk: Callable[[int, int], bytes] | None = None,
    input_bytes: bytes | None = None,
    account_git: bool = True, require_empty_stderr: bool = False,
) -> bytes:
    """Internal shared supervisor; callers own closed command grammars.

    Runtime observation rejects even successful stderr without retaining or
    exposing its contents. Both streams always consume the same output budget.
    """
    if read_chunk is None:
        read_chunk = os.read
    if type(read_chunk) not in (types.FunctionType, types.BuiltinFunctionType):
        raise PublicationError("publication refused")
    started = False
    process: subprocess.Popen[bytes] | None = None
    process_group: int | None = None
    selector = selectors.DefaultSelector()
    failure: BaseException | None = None
    try:
        timeout = budget.start_subprocess(10.0)
        started = True
        deadline = budget.clock() + timeout
        if input_bytes is not None and type(input_bytes) is not bytes:
            raise PublicationError("publication refused")
        try:
            process = subprocess.Popen(
                command, cwd="/", env=environment,
                stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                pass_fds=pass_fds, close_fds=True, start_new_session=True,
                bufsize=0,
            )
            process_group = process.pid
        except OSError as exc:
            raise PublicationError("publication refused") from exc
        assert process.stdout is not None and process.stderr is not None
        streams = ((process.stdout, "stdout"), (process.stderr, "stderr"))
        for stream, name in streams:
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
        input_offset = 0
        if input_bytes is not None:
            assert process.stdin is not None
            if input_bytes:
                os.set_blocking(process.stdin.fileno(), False)
                selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                process.stdin.close()
        stdout = bytearray()
        stderr_present = False
        total = 0
        while selector.get_map():
            remaining = deadline - budget.clock()
            if remaining <= 0:
                raise PublicationError("publication refused")
            events = selector.select(min(0.05, remaining))
            for key, _ in events:
                if key.data == "stdin":
                    try:
                        written = os.write(
                            key.fileobj.fileno(),
                            input_bytes[input_offset:input_offset + 65536],
                        )
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    input_offset += written
                    if input_offset == len(input_bytes):
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                    continue
                try:
                    chunk = read_chunk(key.fileobj.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                total += len(chunk)
                budget.charge_subprocess_output(len(chunk))
                if total > _MAX_GIT_OUTPUT:
                    raise PublicationError("publication refused")
                if key.data == "stdout":
                    stdout.extend(chunk)
                else:
                    stderr_present = True
        child_status = None
        while child_status is None:
            if deadline - budget.clock() <= 0:
                raise PublicationError("publication refused")
            child_status = os.waitid(
                os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT,
            )
            if child_status is None:
                time.sleep(0.001)
        if account_git:
            budget.charge_git(total)
        if (child_status.si_code != os.CLD_EXITED or child_status.si_status != 0
                or (require_empty_stderr and stderr_present)):
            raise PublicationError("publication refused")
        return bytes(stdout)
    except BaseException as exc:
        failure = exc
        raise
    finally:
        selector.close()
        if process is not None:
            # A BaseException may land between Popen returning and the explicit
            # assignment above; start_new_session still makes this PID our PGID.
            _retire_process_group(
                process, process.pid if process_group is None else process_group,
            )
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
        if started:
            try:
                budget.finish_subprocess()
            except BaseException:
                if failure is None:
                    raise


def _git_command(
    repository_fd: int,
    arguments: tuple[str, ...],
    budget: OperationBudget,
    *, commit_environment: bool = False,
) -> bytes:
    """Run one bounded, configuration-isolated Git command on a retained repo."""
    retained = f"/proc/self/fd/{repository_fd}"
    command = [
        "/usr/bin/git", "-C", retained, "--no-optional-locks", "--literal-pathspecs",
        "-c", "core.quotepath=false", "-c", "core.autocrlf=false",
        "-c", "core.filemode=true", "-c", "core.fsmonitor=false",
        "-c", "maintenance.auto=false", "-c", "gc.auto=0",
        "-c", "gc.autoDetach=false",
        "-c", "core.attributesFile=/dev/null",
        "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
        "-c", "tag.gpgSign=false", "-c", "credential.helper=",
        "-c", "credential.interactive=false", "-c", "core.askPass=/bin/false",
        "-c", "protocol.allow=never", "-c", "log.showSignature=false",
        "-c", "gpg.program=/bin/false", "-c", "gpg.openpgp.program=/bin/false",
        "-c", "gpg.ssh.program=/bin/false", "-c", "gpg.x509.program=/bin/false",
        *arguments,
    ]
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/nonexistent",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        "GIT_EDITOR": "/bin/false",
        "GIT_SEQUENCE_EDITOR": "/bin/false",
    }
    if commit_environment:
        environment.update({
            "GIT_AUTHOR_NAME": "Wildstone Catalog",
            "GIT_AUTHOR_EMAIL": "catalog@wildstone.invalid",
            "GIT_COMMITTER_NAME": "Wildstone Catalog",
            "GIT_COMMITTER_EMAIL": "catalog@wildstone.invalid",
        })
    return _run_git_process(command, (repository_fd,), environment, budget)


def _git_text(
    repository_fd: int, arguments: tuple[str, ...], budget: OperationBudget,
) -> str:
    try:
        return _git_command(repository_fd, arguments, budget).decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise PublicationError("publication refused") from exc


def _exact_candidate_inventory(plan: PublicationPlan) -> int:
    """Reopen and verify the descriptor-bound prepared candidate."""
    session = plan._session
    session.root.revalidate()
    projects_fd = os.open("projects", _OPEN_DIRECTORY, dir_fd=session.session_fd)
    try:
        candidate_fd = os.open(plan.project_name, _OPEN_DIRECTORY, dir_fd=projects_fd)
    finally:
        os.close(projects_fd)
    try:
        plan._candidate_snapshot.revalidate()
        observed = inventory_project_files(
            plan.candidate, root_descriptor=candidate_fd,
            operation_budget=plan._operation_budget,
        )
        expected = tuple(
            (item.path, item.executable, item.content) for item in plan.inventory
        )
        if tuple(
            (item.path, item.executable, item.content) for item in observed
        ) != expected:
            raise PublicationError("publication refused")
        plan._candidate_snapshot.revalidate()
        return candidate_fd
    except BaseException:
        os.close(candidate_fd)
        raise


def _renameat2(
    old_directory_fd: int, old_name: str,
    new_directory_fd: int, new_name: str, flags: int,
) -> None:
    """Invoke Linux renameat2 with only reviewed atomic publication flags."""
    if (
        flags not in {_RENAME_NOREPLACE, _RENAME_EXCHANGE}
        or not old_name or not new_name
        or "/" in old_name or "/" in new_name
        or "\0" in old_name or "\0" in new_name
    ):
        raise PublicationError("publication refused")
    libc = ctypes.CDLL(None, use_errno=True)
    function = getattr(libc, "renameat2", None)
    if function is None:
        raise PublicationError("publication refused")
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(
        old_directory_fd, os.fsencode(old_name),
        new_directory_fd, os.fsencode(new_name), flags,
    ) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


class _PublicationNamespaceState(Enum):
    PRE_MOVE = "pre-move"
    EXACT_NEW_MOVE = "exact-new-move"
    EXACT_EXCHANGE = "exact-exchange"
    EXACT_ROLLED_BACK = "exact-rolled-back"
    COMMITTED_DESTINATION = "committed-destination"
    UNKNOWN = "unknown"


class _PublicationNamespaceTransaction:
    """Classify publication only from retained descriptors and exact snapshots."""

    def __init__(self, plan: PublicationPlan) -> None:
        self.plan = plan
        self.projects_fd = -1
        self.private_projects_fd = -1
        self.candidate_fd = -1
        self.destination_fd = -1
        self.private_projects_mode: int | None = None
        self.candidate_mode = stat.S_IMODE(plan._candidate_snapshot.root_identity[2])
        self.destination_mode = None
        self.prior_name = "previous-project"
        try:
            self.projects_fd = os.dup(plan._projects_namespace.projects_fd)
            self.private_projects_fd = os.open(
                "projects", _OPEN_DIRECTORY, dir_fd=plan._session.session_fd,
            )
            self.private_projects_mode = stat.S_IMODE(
                os.fstat(self.private_projects_fd).st_mode,
            )
            plan._operation_budget.charge_durable_inspection()
            os.fchmod(self.private_projects_fd, 0o700)
            self.candidate_fd = os.dup(plan._candidate_snapshot.root_fd)
            plan._operation_budget.charge_durable_inspection()
            os.fchmod(self.candidate_fd, 0o700)
            if plan._destination_snapshot is not None:
                self.destination_fd = os.dup(plan._destination_snapshot.root_fd)
                self.destination_mode = stat.S_IMODE(
                    plan._destination_snapshot.root_identity[2],
                )
                plan._operation_budget.charge_durable_inspection()
                os.fchmod(self.destination_fd, 0o700)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        failure: BaseException | None = None
        restorations = (
            (self.destination_fd, self.destination_mode),
            (self.candidate_fd, self.candidate_mode),
            (self.private_projects_fd, self.private_projects_mode),
        )
        close_budget = (
            OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS)
            if self.plan._operation_budget.exhausted()
            else self.plan._operation_budget
        )
        for descriptor, mode in restorations:
            if descriptor < 0 or mode is None:
                continue
            try:
                close_budget.charge_durable_inspection()
                os.fchmod(descriptor, mode)
                close_budget.charge_durable_inspection()
                os.fsync(descriptor)
            except BaseException as exc:
                failure = failure or exc
        for attribute in ("destination_fd", "candidate_fd", "private_projects_fd", "projects_fd"):
            descriptor = getattr(self, attribute)
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except BaseException as exc:
                    failure = failure or exc
                setattr(self, attribute, -1)
        if failure is not None:
            raise failure

    @staticmethod
    def _missing(parent_fd: int, name: str) -> bool:
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        return False

    def _matches(
        self, parent_fd: int, name: str, expected: _TreeSnapshot,
    ) -> bool:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if _namespace_identity(info) != _namespace_identity_from_tuple(expected.root_identity):
                return False
            descriptor = os.open(name, _OPEN_DIRECTORY, dir_fd=parent_fd)
        except (FileNotFoundError, NotADirectoryError, OSError):
            return False
        observed = None
        try:
            observed = _TreeSnapshot.capture_once(
                expected.root, root_descriptor=descriptor,
                operation_budget=self.plan._operation_budget,
            )
            if (
                _namespace_identity_from_tuple(expected.root_identity)
                != _namespace_identity_from_tuple(observed.root_identity)
                or set(expected.records) != set(observed.records)
            ):
                return False
            return all(
                expected.records[path] == observed.records[path]
                for path in expected.records
            )
        except (ValidationError, OSError, ValueError, TypeError):
            return False
        finally:
            if observed is not None:
                observed.close()
            os.close(descriptor)

    def capture_named(self, parent_fd: int, name: str) -> _TreeSnapshot:
        descriptor = os.open(name, _OPEN_DIRECTORY, dir_fd=parent_fd)
        try:
            return _TreeSnapshot.capture_once(
                self.plan.destination, root_descriptor=descriptor,
                operation_budget=self.plan._operation_budget,
            )
        finally:
            os.close(descriptor)

    def classify(self) -> _PublicationNamespaceState:
        self.plan._operation_budget.charge_durable_inspection()
        candidate = self.plan._candidate_snapshot
        previous = self.plan._destination_snapshot
        private_candidate = self._matches(
            self.private_projects_fd, self.plan.project_name, candidate,
        )
        public_candidate = self._matches(
            self.projects_fd, self.plan.project_name, candidate,
        )
        prior_missing = self._missing(self.private_projects_fd, self.prior_name)
        if previous is None:
            destination_missing = self._missing(self.projects_fd, self.plan.project_name)
            if private_candidate and destination_missing and prior_missing:
                return _PublicationNamespaceState.PRE_MOVE
            if public_candidate and not private_candidate and prior_missing:
                return _PublicationNamespaceState.EXACT_NEW_MOVE
            return _PublicationNamespaceState.UNKNOWN

        public_previous = self._matches(
            self.projects_fd, self.plan.project_name, previous,
        )
        private_previous = self._matches(
            self.private_projects_fd, self.plan.project_name, previous,
        )
        retained_previous = self._matches(
            self.private_projects_fd, self.prior_name, previous,
        )
        if private_candidate and public_previous and prior_missing:
            return _PublicationNamespaceState.PRE_MOVE
        if public_candidate and private_previous and prior_missing:
            return _PublicationNamespaceState.EXACT_EXCHANGE
        if public_candidate and not private_candidate and retained_previous:
            return _PublicationNamespaceState.COMMITTED_DESTINATION
        if (
            private_candidate and not public_candidate and prior_missing
            and not self._missing(self.projects_fd, self.plan.project_name)
        ):
            # The retained old descriptor may have been renamed externally while
            # a foreign object occupies the canonical name. Nothing is removed.
            return _PublicationNamespaceState.EXACT_ROLLED_BACK
        return _PublicationNamespaceState.UNKNOWN

    def retain_previous(self) -> None:
        if self.classify() is not _PublicationNamespaceState.EXACT_EXCHANGE:
            raise PublicationRecoveryRequired(self.plan._session.name)
        self.plan._operation_budget.charge_namespace_entry()
        os.rename(
            self.plan.project_name, self.prior_name,
            src_dir_fd=self.private_projects_fd, dst_dir_fd=self.private_projects_fd,
        )
        self.plan._operation_budget.charge_durable_inspection()
        os.fsync(self.private_projects_fd)
        if self.classify() is not _PublicationNamespaceState.COMMITTED_DESTINATION:
            raise PublicationRecoveryRequired(self.plan._session.name)


def _publish_inventory(
    transaction: _PublicationNamespaceTransaction, *,
    before_rename_hook=None, after_rename_hook=None,
    before_rollback_hook=None, after_rollback_hook=None,
) -> None:
    """Move the exact prepared tree and classify every atomic namespace result."""
    plan = transaction.plan
    previous = plan._destination_snapshot
    if transaction.classify() is not _PublicationNamespaceState.PRE_MOVE:
        raise PublicationRecoveryRequired(plan._session.name)

    if previous is None:
        try:
            if before_rename_hook is not None:
                before_rename_hook()
            plan._operation_budget.charge_namespace_entry()
            _renameat2(
                transaction.private_projects_fd, plan.project_name,
                transaction.projects_fd, plan.project_name,
                _RENAME_NOREPLACE,
            )
            if after_rename_hook is not None:
                after_rename_hook()
        except BaseException as exc:
            state = transaction.classify()
            if state is _PublicationNamespaceState.EXACT_NEW_MOVE:
                raise PublicationRecoveryRequired(plan._session.name) from exc
            if state is _PublicationNamespaceState.PRE_MOVE:
                raise
            raise PublicationRecoveryRequired(plan._session.name) from exc
        if transaction.classify() is not _PublicationNamespaceState.EXACT_NEW_MOVE:
            raise PublicationRecoveryRequired(plan._session.name)
        plan._operation_budget.charge_durable_inspection()
        os.fsync(transaction.projects_fd)
        return

    # The retained old destination is revalidated immediately before the race
    # injection boundary and the exchange itself.
    if not transaction._matches(transaction.projects_fd, plan.project_name, previous):
        raise PublicationRecoveryRequired(plan._session.name)
    abnormal: BaseException | None = None
    try:
        if before_rename_hook is not None:
            before_rename_hook()
        plan._operation_budget.charge_namespace_entry()
        _renameat2(
            transaction.private_projects_fd, plan.project_name,
            transaction.projects_fd, plan.project_name,
            _RENAME_EXCHANGE,
        )
        if after_rename_hook is not None:
            after_rename_hook()
    except BaseException as exc:
        abnormal = exc

    state = transaction.classify()
    if state is _PublicationNamespaceState.EXACT_EXCHANGE:
        transaction.retain_previous()
        plan._operation_budget.charge_durable_inspection()
        os.fsync(transaction.projects_fd)
        if abnormal is not None:
            raise PublicationRecoveryRequired(plan._session.name) from abnormal
        return
    if state is _PublicationNamespaceState.PRE_MOVE:
        if abnormal is not None:
            raise abnormal
        raise PublicationRecoveryRequired(plan._session.name)
    if state is _PublicationNamespaceState.EXACT_ROLLED_BACK:
        raise PublicationRecoveryRequired(plan._session.name) from abnormal

    # A foreign destination was exchanged into our private slot. Exchange it
    # back before any possible removal, then classify the durable rollback.
    foreign_snapshot = None
    try:
        foreign_snapshot = transaction.capture_named(
            transaction.private_projects_fd, plan.project_name,
        )
        if before_rollback_hook is not None:
            before_rollback_hook()
    except BaseException as exc:
        abnormal = abnormal or exc
    rollback_verified = (
        foreign_snapshot is not None
        and transaction._matches(
            transaction.private_projects_fd, plan.project_name, foreign_snapshot,
        )
        and transaction._matches(
            transaction.projects_fd, plan.project_name, plan._candidate_snapshot,
        )
    )
    if rollback_verified:
        try:
            plan._operation_budget.charge_namespace_entry()
            _renameat2(
                transaction.private_projects_fd, plan.project_name,
                transaction.projects_fd, plan.project_name,
                _RENAME_EXCHANGE,
            )
        except BaseException as exc:
            abnormal = abnormal or exc
    try:
        if after_rollback_hook is not None:
            after_rollback_hook()
    except BaseException as exc:
        abnormal = abnormal or exc
    rolled_back = transaction.classify()
    foreign_restored = (
        foreign_snapshot is not None
        and transaction._matches(
            transaction.projects_fd, plan.project_name, foreign_snapshot,
        )
    )
    if foreign_snapshot is not None:
        foreign_snapshot.close()
    if (
        rolled_back is not _PublicationNamespaceState.EXACT_ROLLED_BACK
        or not foreign_restored
    ):
        raise PublicationRecoveryRequired(plan._session.name) from abnormal
    raise PublicationRecoveryRequired(plan._session.name) from abnormal


def _status_paths(raw: bytes) -> tuple[tuple[bytes, str], ...]:
    records = raw.split(b"\0")
    result: list[tuple[bytes, str]] = []
    for record in records:
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            raise PublicationError("publication refused")
        try:
            path = record[3:].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PublicationError("publication refused") from exc
        result.append((record[:2], path))
    return tuple(result)


def _clean_git_baseline(
    repository_fd: int, budget: OperationBudget, *, preparation: bool = False,
) -> tuple[str, str, bytes]:
    """Capture one coherent attached, clean HEAD/index/status baseline."""
    message = "publication preparation refused" if preparation else "publication refused"
    try:
        branch = _git_text(repository_fd, ("symbolic-ref", "-q", "HEAD"), budget)
        head = _git_text(repository_fd, ("rev-parse", "--verify", "HEAD^{commit}"), budget)
        # A clean status/conflict check establishes index == HEAD. Reading the
        # committed tree avoids write-tree's cache-tree/index/object mutation
        # during preparation (including a dirty-index refusal).
        tree = _git_text(repository_fd, ("rev-parse", "--verify", "HEAD^{tree}"), budget)
        status = _git_command(
            repository_fd,
            _STATUS_ARGUMENTS,
            budget,
        )
        conflicts = _git_command(repository_fd, ("ls-files", "-u", "-z"), budget)
        head_tree = _git_text(repository_fd, ("show", "-s", "--format=%T", head), budget)
        again = (
            _git_text(repository_fd, ("symbolic-ref", "-q", "HEAD"), budget),
            _git_text(repository_fd, ("rev-parse", "--verify", "HEAD^{commit}"), budget),
            _git_text(repository_fd, ("rev-parse", "--verify", "HEAD^{tree}"), budget),
            _git_command(
                repository_fd,
                _STATUS_ARGUMENTS,
                budget,
            ),
            _git_command(repository_fd, ("ls-files", "-u", "-z"), budget),
        )
    except PublicationError as exc:
        raise PublicationError(message) from exc
    if (
        not branch.startswith("refs/heads/") or conflicts or status
        or tree != head_tree or again != (branch, head, tree, status, conflicts)
    ):
        raise PublicationError(message)
    return head, tree, status


def _exact_head_index(
    repository_fd: int, budget: OperationBudget, expected_head: str, expected_tree: str,
) -> None:
    first = (
        _git_text(repository_fd, ("rev-parse", "--verify", "HEAD^{commit}"), budget),
        _git_text(repository_fd, ("write-tree",), budget),
        _git_command(repository_fd, ("ls-files", "-u", "-z"), budget),
    )
    second = (
        _git_text(repository_fd, ("rev-parse", "--verify", "HEAD^{commit}"), budget),
        _git_text(repository_fd, ("write-tree",), budget),
        _git_command(repository_fd, ("ls-files", "-u", "-z"), budget),
    )
    if first != second or first != (expected_head, expected_tree, b""):
        raise PublicationError("publication refused")


def _action_refused(exc: BaseException | None = None) -> PublicationError:
    error = PublicationError("custody action refused")
    if exc is not None:
        error.__cause__ = exc
    return error


def _direct_fields(value: object, names: tuple[str, ...]) -> tuple[object, ...]:
    try:
        return tuple(object.__getattribute__(value, name) for name in names)
    except (AttributeError, TypeError) as exc:
        raise _action_refused(exc)


def _sanitize_catalog_reference(reference: object) -> CatalogReference:
    if type(reference) is not CatalogReference:
        raise _action_refused()
    catalog_id, version, digest = _direct_fields(
        reference, ("id", "version", "digest"),
    )
    if not all(type(value) is str for value in (catalog_id, version, digest)):
        raise _action_refused()
    try:
        return CatalogReference(catalog_id, version, digest)
    except (TypeError, ValueError, ValidationError) as exc:
        raise _action_refused(exc)


def _sanitize_private_diff_evidence(evidence: object) -> PrivateDiffEvidence:
    if type(evidence) is not PrivateDiffEvidence:
        raise _action_refused()
    path, digest, identity, root_identity, root_entries = _direct_fields(
        evidence, ("path", "sha256", "identity", "root_identity", "root_entries"),
    )
    if (
        type(path) is not _CONCRETE_PATH_TYPE
        or type(digest) is not str
        or _LOWER_SHA256.fullmatch(digest) is None
        or type(identity) is not tuple
        or len(identity) != 7
        or any(type(value) is not int for value in identity)
        or (
            root_identity is not None
            and (
                type(root_identity) is not tuple
                or len(root_identity) != 3
                or any(type(value) is not int for value in root_identity)
            )
        )
        or type(root_entries) is not tuple
        or any(type(value) is not str for value in root_entries)
    ):
        raise _action_refused()
    return PrivateDiffEvidence(
        path, digest, tuple(identity),
        None if root_identity is None else tuple(root_identity),
        tuple(root_entries),
    )


def _sanitize_action_intent(intent: object) -> ActionIntent:
    if type(intent) is not ActionIntent:
        raise _action_refused()
    action, project, service, host, source, evidence = _direct_fields(
        intent,
        ("action", "project_name", "service_id", "observing_host", "source", "diff_evidence"),
    )
    if (
        type(action) is not CustodyAction
        or not (
            action is CustodyAction.PUBLISH
            or action is CustodyAction.ADOPT
            or action is CustodyAction.RESET
        )
        or any(type(value) is not str for value in (project, service, host, source))
        or _PROJECT.fullmatch(project) is None
        or project == "managed"
        or _SERVICE_ID.fullmatch(service) is None
        or _HOST_ID.fullmatch(host) is None
    ):
        raise _action_refused()
    sanitized_evidence = (
        None if evidence is None else _sanitize_private_diff_evidence(evidence)
    )
    if (
        action is CustodyAction.PUBLISH and sanitized_evidence is not None
        or action is CustodyAction.ADOPT and sanitized_evidence is None
        or action is CustodyAction.RESET and sanitized_evidence is not None
    ):
        raise _action_refused()
    return ActionIntent(action, project, service, host, source, sanitized_evidence)


def _validate_action_intent(intent: object, request: PublicationRequest) -> ActionIntent:
    sanitized = _sanitize_action_intent(intent)
    project, service, host, reference, reset_capability = _direct_fields(
        request,
        ("project_name", "service_id", "observing_host", "catalog_ref", "_reset_capability"),
    )
    if (
        type(project) is not str
        or type(service) is not str
        or type(host) is not str
        or (sanitized.project_name, sanitized.service_id, sanitized.observing_host)
        != (project, service, host)
    ):
        raise _action_refused()
    if reference is not None:
        reference = _sanitize_catalog_reference(reference)
    if sanitized.action is CustodyAction.PUBLISH:
        valid_source = sanitized.source == "working-tree"
    elif sanitized.action is CustodyAction.ADOPT:
        if reference is None:
            valid_source = sanitized.source == "custom"
        else:
            valid_source = sanitized.source == (
                f"catalog:{reference.id}:{reference.version}:{reference.digest}"
            )
    elif sanitized.action is CustodyAction.RESET:
        valid_source = reset_capability is _RESET_CAPABILITY
    else:  # Defensive even though the sanitizer closes the enum above.
        valid_source = False
    if not valid_source:
        raise _action_refused()
    return sanitized


def _sanitize_reset_request(
    intent: object, request: object,
) -> tuple[ActionIntent, ResetRequest]:
    if type(request) is not ResetRequest or type(intent) is not ActionIntent:
        raise _action_refused()
    sanitized_intent = _sanitize_action_intent(intent)
    if sanitized_intent.action is not CustodyAction.RESET:
        raise _action_refused()
    (
        project, service, host, known_hosts, source, catalog_path,
        catalog_source_root, repository_root, transaction_root,
        private_diff_root, prohibited_roots,
    ) = _direct_fields(request, (
        "project_name", "service_id", "observing_host", "known_hosts", "source",
        "catalog_path", "catalog_source_root", "repository_root", "transaction_root",
        "private_diff_root", "prohibited_roots",
    ))
    if (
        type(project) is not str
        or type(service) is not str
        or type(host) is not str
        or (sanitized_intent.project_name, sanitized_intent.service_id,
            sanitized_intent.observing_host) != (project, service, host)
        or _PROJECT.fullmatch(project) is None
        or project == "managed"
        or _SERVICE_ID.fullmatch(service) is None
        or _HOST_ID.fullmatch(host) is None
        or type(known_hosts) is not dict
        or type(prohibited_roots) is not tuple
    ):
        raise _action_refused()
    paths = (
        catalog_path, catalog_source_root, repository_root,
        transaction_root, private_diff_root,
    )
    if any(type(path) is not _CONCRETE_PATH_TYPE for path in paths):
        raise _action_refused()
    if any(type(path) is not _CONCRETE_PATH_TYPE for path in prohibited_roots):
        raise _action_refused()
    copied_hosts: dict[str, tuple[str, ...]] = {}
    if len(known_hosts) > MAX_KNOWN_HOSTS:
        raise _action_refused()
    assignment_count = 0
    for assigned_host, assignments in known_hosts.items():
        if type(assigned_host) is not str or type(assignments) not in (list, tuple):
            raise _action_refused()
        if len(assignments) > MAX_COLLECTION_ITEMS:
            raise _action_refused()
        copied: list[str] = []
        for assignment in assignments:
            if type(assignment) is not str:
                raise _action_refused()
            copied.append(assignment)
        assignment_count += len(copied)
        if assignment_count > MAX_HOST_ASSIGNMENTS:
            raise _action_refused()
        copied_hosts[assigned_host] = tuple(copied)
    if host not in copied_hosts or project not in copied_hosts[host]:
        raise _action_refused()
    if type(source) is GitResetSource:
        (commit,) = _direct_fields(source, ("commit",))
        if type(commit) is not str or sanitized_intent.source != "git:" + commit:
            raise _action_refused()
        sanitized_source: GitResetSource | CatalogResetSource = GitResetSource(commit)
    elif type(source) is CatalogResetSource:
        (reference,) = _direct_fields(source, ("reference",))
        sanitized_reference = _sanitize_catalog_reference(reference)
        if sanitized_intent.source != (
            f"catalog:{sanitized_reference.id}:{sanitized_reference.version}:"
            f"{sanitized_reference.digest}"
        ):
            raise _action_refused()
        sanitized_source = CatalogResetSource(sanitized_reference)
    else:
        raise _action_refused()
    return sanitized_intent, ResetRequest(
        project_name=project, service_id=service,
        observing_host=host, known_hosts=copied_hosts,
        source=sanitized_source, catalog_path=catalog_path,
        catalog_source_root=catalog_source_root,
        repository_root=repository_root,
        transaction_root=transaction_root,
        private_diff_root=private_diff_root,
        prohibited_roots=tuple(prohibited_roots),
    )


def _write_reset_file(root: Path, relative: str, content: bytes, executable: bool) -> None:
    parts = relative.split("/")
    if (
        not parts or any(not part or part in {".", ".."} for part in parts)
        or PurePosixPath(relative).as_posix() != relative
    ):
        raise _action_refused()
    parent = root
    for component in parts[:-1]:
        parent = parent / component
        try:
            parent.mkdir(mode=0o700)
        except FileExistsError:
            info = parent.stat(follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise _action_refused()
    parent_fd = os.open(parent, _OPEN_DIRECTORY)
    try:
        descriptor = os.open(
            parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o700 if executable else 0o600, dir_fd=parent_fd,
        )
    finally:
        os.close(parent_fd)
    try:
        if os.write(descriptor, content) != len(content):
            raise _action_refused()
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _prohibited_definition(relative: str, content: bytes) -> bool:
    lowered_path = relative.casefold()
    components = re.split(r"[./_-]", lowered_path)
    if (
        relative == ".env" or lowered_path.endswith("/.env")
        or any(value in {
            "password", "token", "secret", "credential", "privatekey", "private-key",
        } for value in components)
    ):
        return True
    lowered = content.lower()
    return any(marker in lowered for marker in (
        b"-----begin private key-----", b"-----begin rsa private key-----",
        b"password=", b"token=", b"secret=",
    ))


def _inventory_map(inventory) -> dict[str, tuple[bool, bytes]]:
    return {item.path: (item.executable, item.content) for item in inventory}


def _derived_application_roots(inventory, project: str) -> tuple[Path, ...]:
    """Derive every declared/effective application-data source or refuse."""
    try:
        metadata_items = [item for item in inventory if item.path == "project.metadata.json"]
        compose_items = [item for item in inventory if item.path == "compose.rendered.json"]
        if len(metadata_items) != 1 or len(compose_items) != 1:
            raise _action_refused()
        metadata = json.loads(metadata_items[0].content)
        compose = json.loads(compose_items[0].content)
        schema_version = metadata["schema_version"]
        if type(schema_version) is not int or schema_version not in {1, 2, 3}:
            raise _action_refused()
        storage = metadata["persistent_storage"]
        artifacts = metadata["backup"].get("artifacts")
        if type(storage) is not list or (schema_version == 1 and type(artifacts) is not list):
            raise _action_refused()
        roots: set[Path] = set()
        ids: set[str] = set()
        for item in storage:
            expected_fields = (
                {"id", "kind", "source", "target"}
                if schema_version == 1 else
                {"id", "kind", "role", "source", "target", "create_host_path", "continuity"}
            )
            if (
                type(item) is not dict
                or set(item) != expected_fields
                or item["kind"] != "bind" or type(item["source"]) is not str
                or not Path(item["source"]).is_absolute()
            ):
                raise _action_refused()
            if schema_version in {2, 3} and (
                item["role"] not in {"application-state", "bulk-media"}
                or item["continuity"] not in {"backup-restore", "require-existing"}
                or item["create_host_path"] is not False
            ):
                raise _action_refused()
            source_path = Path(item["source"])
            source = (
                _canonical_path(source_path, directory=True)
                if source_path.exists() else source_path.resolve(strict=False)
            )
            roots.add(source); ids.add(item["id"])
        if schema_version == 1 and set(artifacts) != ids:
            raise _action_refused()
        services = compose.get("services")
        if type(services) is not dict:
            raise _action_refused()
        observed: set[Path] = set()
        observed_writable: set[Path] = set()
        for service in services.values():
            if type(service) is not dict:
                raise _action_refused()
            volumes = service.get("volumes", [])
            if type(volumes) is not list:
                raise _action_refused()
            for volume in volumes:
                if type(volume) is not dict or volume.get("type") not in {"bind", "volume"}:
                    raise _action_refused()
                source = volume.get("source")
                if type(source) is not str or not source:
                    raise _action_refused()
                if volume["type"] == "bind":
                    if not Path(source).is_absolute():
                        raise _action_refused()
                    source_path = Path(source)
                    canonical_source = (
                        _canonical_path(source_path, directory=True)
                        if source_path.exists() else source_path.resolve(strict=False)
                    )
                    observed.add(canonical_source)
                    if schema_version in {2, 3}:
                        if type(volume.get("read_only", False)) is not bool:
                            raise _action_refused()
                        if volume.get("read_only", False) is False:
                            observed_writable.add(canonical_source)
                else:
                    # The daemon's volume root is mandatory below; this exact
                    # effective spelling additionally protects project-scoped names.
                    observed.add(Path("/var/lib/docker/volumes") / source / "_data")
        if not roots.issubset(observed):
            raise _action_refused()
        if schema_version in {2, 3}:
            if roots != observed_writable:
                raise _action_refused()
            return tuple(sorted(roots, key=str))
        return tuple(sorted(roots | observed, key=str))
    except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise _action_refused(exc)


def _private_diff_document(
    old_commit: str, new_source: dict[str, str], old_inventory, new_inventory,
) -> bytes:
    old_map = _inventory_map(old_inventory)
    new_map = _inventory_map(new_inventory)
    changes = []
    for path in sorted(set(old_map) | set(new_map)):
        old = old_map.get(path)
        new = new_map.get(path)
        if old == new:
            continue
        changes.append({
            "new_mode": None if new is None else ("100755" if new[0] else "100644"),
            "new_sha256": None if new is None else hashlib.sha256(new[1]).hexdigest(),
            "old_mode": None if old is None else ("100755" if old[0] else "100644"),
            "old_sha256": None if old is None else hashlib.sha256(old[1]).hexdigest(),
            "path": path,
        })
    if not changes:
        raise _action_refused()
    document = {
        "changes": changes,
        "format": "wildstone-private-diff-v1",
        "new_source": new_source,
        "old_source": {"commit": old_commit},
        "schema_version": 1,
    }
    return (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _write_private_diff(root: Path, raw: bytes) -> PrivateDiffEvidence:
    name = "custody-diff-" + secrets.token_hex(16) + ".json"
    temporary = "." + name + ".tmp"
    root_fd = os.open(root, _OPEN_DIRECTORY)
    descriptor = -1
    try:
        before = tuple(sorted(os.listdir(root_fd)))
        if len({value.casefold() for value in before}) != len(before):
            raise _action_refused()
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600, dir_fd=root_fd,
        )
        if os.write(descriptor, raw) != len(raw):
            raise _action_refused()
        os.fsync(descriptor)
        os.close(descriptor); descriptor = -1
        os.rename(temporary, name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
        os.fsync(root_fd)
        path = root / name
        read_fd = os.open(name, _OPEN_FILE, dir_fd=root_fd)
        try:
            info = os.fstat(read_fd)
            observed = b""
            while len(observed) < info.st_size:
                chunk = os.read(read_fd, info.st_size - len(observed))
                if not chunk:
                    break
                observed += chunk
        finally:
            os.close(read_fd)
        if (
            observed != raw or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or tuple(sorted(os.listdir(root_fd))) != tuple(sorted((*before, name)))
            or any(value.casefold() == name.casefold() for value in before)
        ):
            raise _action_refused()
        return PrivateDiffEvidence(
            path, hashlib.sha256(raw).hexdigest(), _object_identity(info),
            _namespace_identity(os.fstat(root_fd)), tuple(sorted((*before, name))),
        )
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary, dir_fd=root_fd)
        except FileNotFoundError:
            pass
        os.close(root_fd)


_PRIVATE_DIFF_MAX_BYTES = 1024 * 1024
_PRIVATE_DIFF_MAX_CHANGES = 4096
_LOWER_SHA256 = re.compile(r"[0-9a-f]{64}")
_FULL_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _closed_json(raw: bytes) -> object:
    depth = 0
    in_string = False
    escaped = False
    for value in raw:
        if in_string:
            if escaped:
                escaped = False
            elif value == 0x5C:
                escaped = True
            elif value == 0x22:
                in_string = False
            continue
        if value == 0x22:
            in_string = True
        elif value in (0x7B, 0x5B):
            depth += 1
            if depth > 8:
                raise ValueError
        elif value in (0x7D, 0x5D):
            depth -= 1
            if depth < 0:
                raise ValueError
    if in_string or depth != 0:
        raise ValueError

    def closed_object(pairs):
        result = {}
        for key, value in pairs:
            if type(key) is not str or key in result:
                raise ValueError
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=closed_object)


def _validate_private_diff_document(raw: bytes) -> dict[str, object]:
    if not raw or len(raw) > _PRIVATE_DIFF_MAX_BYTES:
        raise _action_refused()
    try:
        document = _closed_json(raw)
        if type(document) is not dict or set(document) != {
            "schema_version", "format", "old_source", "new_source", "changes",
        }:
            raise ValueError
        old_source = document["old_source"]
        if (
            type(document["schema_version"]) is not int
            or document["schema_version"] != 1
            or document["format"] != "wildstone-private-diff-v1"
            or type(old_source) is not dict or set(old_source) != {"commit"}
            or type(old_source["commit"]) is not str
            or _FULL_OID.fullmatch(old_source["commit"]) is None
        ):
            raise ValueError
        source = document["new_source"]
        if type(source) is not dict or type(source.get("kind")) is not str:
            raise ValueError
        if source["kind"] == "git":
            if (
                set(source) != {"kind", "commit"}
                or type(source["commit"]) is not str
                or _FULL_OID.fullmatch(source["commit"]) is None
            ):
                raise ValueError
        elif source["kind"] == "catalog":
            if set(source) != {
                "kind", "catalog_id", "catalog_version", "catalog_digest",
            }:
                raise ValueError
            if any(type(source[key]) is not str for key in (
                "catalog_id", "catalog_version", "catalog_digest",
            )):
                raise ValueError
            CatalogReference(
                source["catalog_id"], source["catalog_version"],
                source["catalog_digest"],
            )
        else:
            raise ValueError
        changes = document["changes"]
        if type(changes) is not list or not changes or len(changes) > _PRIVATE_DIFF_MAX_CHANGES:
            raise ValueError
        paths: list[str] = []
        for change in changes:
            if type(change) is not dict or set(change) != {
                "path", "old_mode", "old_sha256", "new_mode", "new_sha256",
            }:
                raise ValueError
            path = change["path"]
            try:
                validate_project_relative_path(path)
            except ValidationError as exc:
                raise ValueError from exc
            sides = []
            for prefix in ("old", "new"):
                mode = change[prefix + "_mode"]
                digest = change[prefix + "_sha256"]
                if mode is None or digest is None:
                    if mode is not None or digest is not None:
                        raise ValueError
                    sides.append(None)
                else:
                    if (
                        type(mode) is not str or mode not in {"100644", "100755"}
                        or type(digest) is not str
                        or _LOWER_SHA256.fullmatch(digest) is None
                    ):
                        raise ValueError
                    sides.append((mode, digest))
            if sides[0] == sides[1] or sides == [None, None]:
                raise ValueError
            paths.append(path)
        if paths != sorted(paths) or len({path.casefold() for path in paths}) != len(paths):
            raise ValueError
        canonical = (
            json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        if raw != canonical:
            raise ValueError
        return document
    except PublicationError:
        raise
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, ValidationError) as exc:
        raise _action_refused(exc)


def _verify_private_diff(evidence: PrivateDiffEvidence) -> dict[str, object]:
    evidence = _sanitize_private_diff_evidence(evidence)
    try:
        info = evidence.path.stat(follow_symlinks=False)
        descriptor = os.open(evidence.path, _OPEN_FILE)
        try:
            current = os.fstat(descriptor)
            if current.st_size < 1 or current.st_size > _PRIVATE_DIFF_MAX_BYTES:
                raise _action_refused()
            raw = b""
            while len(raw) < current.st_size:
                chunk = os.read(descriptor, current.st_size - len(raw))
                if not chunk:
                    break
                raw += chunk
        finally:
            os.close(descriptor)
        document = _validate_private_diff_document(raw)
        if (
            _object_identity(info) != evidence.identity
            or _object_identity(current) != evidence.identity
            or hashlib.sha256(raw).hexdigest() != evidence.sha256
            or not stat.S_ISREG(current.st_mode)
            or current.st_uid != os.geteuid()
            or stat.S_IMODE(current.st_mode) != 0o600 or current.st_nlink != 1
            or evidence.root_identity != _namespace_identity(
                evidence.path.parent.stat(follow_symlinks=False)
            )
            or tuple(sorted(os.listdir(evidence.path.parent))) != evidence.root_entries
        ):
            raise _action_refused()
        return document
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise _action_refused(exc)


def _provenance_source(reference: CatalogReference | None) -> str:
    return "custom" if reference is None else (
        f"catalog:{reference.id}:{reference.version}:{reference.digest}"
    )


def _inventory_provenance(inventory) -> CatalogReference | None:
    items = [item for item in inventory if item.path == "project.metadata.json"]
    if len(items) != 1:
        raise _action_refused()
    document = load_bounded_json(items[0].content)
    raw = document.get("catalog") if isinstance(document, dict) else object()
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"id", "version", "digest"}:
        raise _action_refused()
    return CatalogReference(raw["id"], raw["version"], raw["digest"])


def _validate_adoption_document(
    raw: bytes, *, project: str, service: str, host: str,
    old_source: str, new_source: str,
) -> None:
    try:
        if not raw or len(raw) > _PRIVATE_DIFF_MAX_BYTES:
            raise ValueError
        document = _closed_json(raw)
        if (
            type(document) is not dict
            or set(document) != {
                "schema_version", "format", "project", "service_id", "host",
                "old_source", "new_source", "changes",
            }
            or type(document.get("schema_version")) is not int
            or document.get("schema_version") != 1
            or document.get("format") != "wildstone-adoption-diff-v1"
            or document.get("project") != project
            or document.get("service_id") != service
            or document.get("host") != host
            or document.get("old_source") != old_source
            or document.get("new_source") != new_source
            or type(document.get("changes")) is not list
            or not document["changes"]
            or len(document["changes"]) > MAX_COLLECTION_ITEMS
            or any(
                type(value) is not str or not value or len(value.encode("utf-8")) > 4096
                for value in document["changes"]
            )
            or raw != (
                json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode("utf-8")
        ):
            raise ValueError
    except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise _action_refused(exc)


@dataclass
class _RetainedAdoptionEvidence:
    path: Path
    parent: _PathChainSnapshot
    descriptor: int
    identity: tuple[int, int, int, int, int, int, int, int, int]
    raw: bytes
    digest: str
    closed: bool = False

    @classmethod
    def capture(
        cls, evidence: object, *, project: str, service: str, host: str,
        old_source: str, new_source: str, budget: OperationBudget,
    ) -> "_RetainedAdoptionEvidence":
        parent = None
        descriptor = -1
        try:
            if (
                type(evidence) is not PrivateDiffEvidence
                or type(evidence.path) is not _CONCRETE_PATH_TYPE
                or type(evidence.sha256) is not str
                or _LOWER_SHA256.fullmatch(evidence.sha256) is None
                or type(evidence.identity) is not tuple
                or len(evidence.identity) != 7
                or any(type(value) is not int for value in evidence.identity)
            ):
                raise _action_refused()
            parent = _PathChainSnapshot.capture(evidence.path.parent, budget)
            budget.charge_file_operation()
            descriptor = os.open(
                evidence.path.name, _OPEN_FILE, dir_fd=parent.descriptors[-1],
            )
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size < 1 or info.st_size > _PRIVATE_DIFF_MAX_BYTES
                or _object_identity(info) != evidence.identity
            ):
                raise _action_refused()
            raw = _read_retained_evidence(descriptor, budget)
            current = os.fstat(descriptor)
            path_info = os.stat(
                evidence.path.name, dir_fd=parent.descriptors[-1],
                follow_symlinks=False,
            )
            if (
                _evidence_identity(current) != _evidence_identity(info)
                or _evidence_identity(path_info) != _evidence_identity(info)
                or hashlib.sha256(raw).hexdigest() != evidence.sha256
            ):
                raise _action_refused()
            _validate_adoption_document(
                raw, project=project, service=service, host=host,
                old_source=old_source, new_source=new_source,
            )
            return cls(
                evidence.path, parent, descriptor, _evidence_identity(info),
                raw, evidence.sha256,
            )
        except BaseException:
            if descriptor >= 0:
                os.close(descriptor)
            if parent is not None:
                parent.close()
            raise

    def revalidate(self, budget: OperationBudget) -> None:
        if self.closed:
            raise _action_refused()
        self.parent.revalidate(budget)
        before = os.fstat(self.descriptor)
        raw = _read_retained_evidence(self.descriptor, budget)
        budget.charge_durable_inspection()
        after = os.fstat(self.descriptor)
        path_info = os.stat(
            self.path.name, dir_fd=self.parent.descriptors[-1], follow_symlinks=False,
        )
        if (
            _evidence_identity(before) != self.identity
            or _evidence_identity(after) != self.identity
            or _evidence_identity(path_info) != self.identity
            or raw != self.raw
            or hashlib.sha256(raw).hexdigest() != self.digest
        ):
            raise _action_refused()

    def revalidate_cleanup(
        self, budget: OperationBudget, removed_paths: tuple[Path, ...],
    ) -> None:
        if removed_paths:
            raise _action_refused()
        self.revalidate(budget)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            os.close(self.descriptor)
        finally:
            self.parent.close()


def _revalidate_plan_evidence(plan: PublicationPlan) -> None:
    if plan._reset_guard is not None:
        plan._reset_guard.revalidate(plan._operation_budget)
    if plan._adoption_evidence is not None:
        plan._adoption_evidence.revalidate(plan._operation_budget)


def _defer_reset_guard_failure(
    plan: PublicationPlan, failure: BaseException | None = None,
) -> BaseException | None:
    if plan._reset_guard is None and plan._adoption_evidence is None:
        return failure
    try:
        _revalidate_plan_evidence(plan)
    except (PublicationError, ValidationError, OSError, ValueError, TypeError) as exc:
        return failure or exc
    return failure


def _validated_target_classification(
    report: object, exit_code: object, *, project_name: str, service_id: str,
    relative_path: str, designated_host: str, expected_state: str,
) -> str:
    """Validate every authority record and select one exact target record."""
    report_fields = {"schema_version", "result", "projects"}
    record_fields = {
        "catalog", "changes", "designated_host", "desired_configuration_sha256",
        "name", "observed_sha256", "ownership", "relative_path", "service_id", "state",
    }
    valid_states = {"managed", "modified", "custom"}
    digest_pattern = re.compile(r"[0-9a-f]{64}\Z")
    if (
        any(type(value) is not str for value in (
            project_name, service_id, relative_path, designated_host, expected_state,
        ))
        or expected_state not in valid_states
        or type(report) is not dict
        or type(exit_code) is not int
    ):
        raise PublicationRecoveryRequired(project_name)
    try:
        project_name = validate_project_name(project_name)
        service_id = validate_service_id(service_id)
        designated_host = validate_host_id(designated_host)
        relative_path = validate_canonical_project_path(relative_path, project_name)
    except ValidationError as error:
        raise PublicationRecoveryRequired(project_name) from error
    report_keys = tuple(report.keys())
    if any(type(key) is not str for key in report_keys) or set(report_keys) != report_fields:
        raise PublicationRecoveryRequired(project_name)
    schema_version = report["schema_version"]
    result = report["result"]
    report_projects = report["projects"]
    if (
        type(schema_version) is not int
        or schema_version != 1
        or type(result) is not str
        or (result, exit_code) not in {("clean", 0), ("modified", 1)}
        or type(report_projects) is not list
    ):
        raise PublicationRecoveryRequired(project_name)
    projects = tuple(report_projects)
    related = []
    names: set[str] = set()
    paths: set[str] = set()
    services: set[str] = set()
    observed_modified = False
    for raw_record in projects:
        if type(raw_record) is not dict:
            raise PublicationRecoveryRequired(project_name)
        record_keys = tuple(raw_record.keys())
        if (
            any(type(key) is not str for key in record_keys)
            or set(record_keys) != record_fields
        ):
            raise PublicationRecoveryRequired(project_name)
        record = dict(raw_record)
        catalog = record["catalog"]
        catalog_keys: tuple[str, ...] | None = None
        if catalog is not None:
            if type(catalog) is not dict:
                raise PublicationRecoveryRequired(project_name)
            raw_catalog_keys = tuple(catalog.keys())
            if any(type(key) is not str for key in raw_catalog_keys):
                raise PublicationRecoveryRequired(project_name)
            catalog_keys = raw_catalog_keys
            catalog = dict(catalog)
        changes_value = record["changes"]
        if type(changes_value) is not list:
            raise PublicationRecoveryRequired(project_name)
        changes = tuple(changes_value)
        strings = (
            record["name"], record["service_id"], record["relative_path"],
            record["designated_host"], record["state"], record["ownership"],
            record["desired_configuration_sha256"], record["observed_sha256"],
        )
        if (
            any(type(value) is not str for value in strings)
            or record["state"] not in valid_states
            or record["ownership"] not in {"catalog-project", "custom-project"}
            or any(type(change) is not str for change in changes)
            or len(changes) != len(set(changes))
            or digest_pattern.fullmatch(record["desired_configuration_sha256"]) is None
            or digest_pattern.fullmatch(record["observed_sha256"]) is None
        ):
            raise PublicationRecoveryRequired(project_name)
        try:
            record_name = validate_project_name(record["name"])
            record_service = validate_service_id(record["service_id"])
            record_host = validate_host_id(record["designated_host"])
            record_path = validate_canonical_project_path(
                record["relative_path"], record_name,
            )
        except ValidationError as error:
            raise PublicationRecoveryRequired(project_name) from error
        record = dict(
            record, name=record_name, service_id=record_service,
            designated_host=record_host, relative_path=record_path,
        )
        if (
            record_host != designated_host
            or record_name in names
            or record_path in paths
            or record_service in services
        ):
            raise PublicationRecoveryRequired(project_name)
        catalog_valid = False
        if catalog is not None:
            if (
                catalog_keys is None
                or set(catalog_keys) != {"id", "version", "digest"}
                or any(type(catalog.get(field)) is not str for field in ("id", "version", "digest"))
                or re.fullmatch(r"[1-9][0-9]{0,9}", catalog["version"]) is None
                or digest_pattern.fullmatch(catalog["digest"]) is None
            ):
                raise PublicationRecoveryRequired(project_name)
            try:
                catalog["id"] = validate_project_name(catalog["id"])
            except ValidationError as error:
                raise PublicationRecoveryRequired(project_name) from error
            catalog_valid = True
        semantically_clean = (
            not changes
            and record["observed_sha256"] == record["desired_configuration_sha256"]
        )
        state_coherent = (
            record["state"] in {"managed", "modified"}
            and record["ownership"] == "catalog-project"
            and catalog_valid
            and semantically_clean
        ) or (
            record["state"] == "custom"
            and record["ownership"] == "custom-project"
            and catalog is None
            and semantically_clean
        )
        if not state_coherent:
            raise PublicationRecoveryRequired(project_name)
        names.add(record["name"])
        paths.add(record["relative_path"])
        services.add(record["service_id"])
        observed_modified = observed_modified or record["state"] == "modified"
        if (
            record["name"] == project_name
            or record["service_id"] == service_id
            or record["relative_path"] == relative_path
        ):
            related.append(record)
    if (
        (result == "modified") != observed_modified
        or len(related) != 1
    ):
        raise PublicationRecoveryRequired(project_name)
    target = related[0]
    if (
        target["name"] != project_name
        or target["service_id"] != service_id
        or target["relative_path"] != relative_path
        or target["designated_host"] != designated_host
        or target["state"] != expected_state
    ):
        raise PublicationRecoveryRequired(project_name)
    return expected_state


class Publication:
    """Prepare and publish one exact canonical project."""

    def __init__(
        self, *, copy_component_hook=None, copy_file_hook=None,
        before_session_hook=None, after_session_hook=None, after_preflight_hook=None,
        after_copy_hook=None, after_render_hook=None,
        before_verify_hook=None, before_chmod_hook=None,
        after_verify_hook=None, before_return_hook=None,
        after_commit_hook=None,
        before_publish_rename_hook=None, after_publish_rename_hook=None,
        before_publish_rollback_hook=None, after_publish_rollback_hook=None,
        before_commit_hook=None, _fault_injector=None,
        cleanup_hook=None, cleanup_removal_hook=None, cleanup_after_remove_hook=None,
        operation_limits: OperationLimits = PUBLICATION_OPERATION_LIMITS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._copy_component_hook = copy_component_hook
        self._copy_file_hook = copy_file_hook
        self._before_session_hook = before_session_hook
        self._after_session_hook = after_session_hook
        self._after_preflight_hook = after_preflight_hook
        self._after_copy_hook = after_copy_hook
        self._after_render_hook = after_render_hook
        self._before_verify_hook = before_verify_hook
        self._before_chmod_hook = before_chmod_hook
        self._after_verify_hook = after_verify_hook
        self._before_return_hook = before_return_hook
        self._after_commit_hook = after_commit_hook
        self._before_publish_rename_hook = before_publish_rename_hook
        self._after_publish_rename_hook = after_publish_rename_hook
        self._before_publish_rollback_hook = before_publish_rollback_hook
        self._after_publish_rollback_hook = after_publish_rollback_hook
        self._before_commit_hook = before_commit_hook
        self._fault_injector = _fault_injector
        self._cleanup_hook = cleanup_hook
        self._cleanup_removal_hook = cleanup_removal_hook
        self._cleanup_after_remove_hook = cleanup_after_remove_hook
        self._operation_limits = operation_limits
        self._clock = clock
        self._last_operation_budget: OperationBudget | None = None

    @property
    def operation_usage(self) -> OperationUsage | None:
        """Read-only actual usage for the most recent prepare attempt."""
        if self._last_operation_budget is None:
            return None
        return self._last_operation_budget.usage_snapshot()

    def _fault(self, phase: str, context: object) -> None:
        if self._fault_injector is not None:
            self._fault_injector(phase, context)

    def prepare_action(
        self, intent: ActionIntent, request: PublicationRequest,
    ) -> CustodyPlan:
        """Prepare an explicit publish/adopt intent without persisting it."""
        if type(request) is not PublicationRequest or type(intent) is not ActionIntent:
            raise _action_refused()
        (embedded_intent,) = _direct_fields(request, ("action_intent",))
        sanitized_intent = _sanitize_action_intent(intent)
        try:
            sanitized_request = _sanitize_request(request)
        except PublicationError as exc:
            raise _action_refused(exc)
        if embedded_intent is not None:
            sanitized_embedded = _sanitize_action_intent(embedded_intent)
            if sanitized_embedded != sanitized_intent:
                raise _action_refused()
        sanitized_request = replace(
            sanitized_request, action_intent=sanitized_intent,
        )
        sanitized_intent = _validate_action_intent(
            sanitized_intent, sanitized_request,
        )
        return CustodyPlan(
            sanitized_intent, self.prepare(sanitized_request),
        )

    def publish_action(self, action: CustodyPlan) -> PublicationResult:
        """Verify sanitized ephemeral evidence, then use the existing publisher."""
        if type(action) is not CustodyPlan:
            raise _action_refused()
        intent, publication, diff_evidence, reset_source_root = _direct_fields(
            action, ("intent", "publication", "diff_evidence", "_reset_source_root"),
        )
        if type(publication) is not PublicationPlan or type(intent) is not ActionIntent:
            raise _action_refused()
        sanitized_intent = _sanitize_action_intent(intent)
        project, service, host, retained_intent = _direct_fields(
            publication,
            ("project_name", "service_id", "observing_host", "_action_intent"),
        )
        if any(type(value) is not str for value in (project, service, host)):
            raise _action_refused()
        sanitized_retained = _sanitize_action_intent(retained_intent)
        if (
            (sanitized_intent.project_name, sanitized_intent.service_id,
             sanitized_intent.observing_host) != (project, service, host)
            or sanitized_retained != sanitized_intent
        ):
            raise _action_refused()
        sanitized_diff = (
            None if diff_evidence is None
            else _sanitize_private_diff_evidence(diff_evidence)
        )
        if reset_source_root is not None and type(reset_source_root) is not _CONCRETE_PATH_TYPE:
            raise _action_refused()
        if sanitized_intent.action is CustodyAction.RESET:
            if sanitized_diff is None or reset_source_root is None:
                raise _action_refused()
            reset_guard, operation_budget = _direct_fields(
                publication, ("_reset_guard", "_operation_budget"),
            )
            if type(reset_guard) is not _ResetAncestryGuard:
                raise _action_refused()
            reset_guard.revalidate(operation_budget)
            evidence = _validate_private_diff_document(reset_guard.evidence_bytes)
            source = evidence["new_source"]
            if not isinstance(source, dict):
                raise _action_refused()
            expected_source = (
                "git:" + str(source.get("commit"))
                if source.get("kind") == "git"
                else "catalog:" + ":".join((
                    str(source.get("catalog_id")), str(source.get("catalog_version")),
                    str(source.get("catalog_digest")),
                )) if source.get("kind") == "catalog" else ""
            )
            if sanitized_intent.source != expected_source:
                raise _action_refused()
        elif sanitized_diff is not None or reset_source_root is not None:
            raise _action_refused()
        return self.publish(publication, _capability=_ACTION_PUBLISH_CAPABILITY)

    def prepare_reset(self, intent: ActionIntent, request: ResetRequest) -> CustodyPlan:
        """Prepare an exact historical/catalog candidate and private diff evidence."""
        if type(request) is not ResetRequest or type(intent) is not ActionIntent:
            raise _action_refused()
        intent, request = _sanitize_reset_request(intent, request)
        budget = OperationBudget.start(self._operation_limits, clock=self._clock)
        namespace: _ProjectsNamespace | None = None
        reset_root: Path | None = None
        publication_plan: PublicationPlan | None = None
        reset_guard: _ResetAncestryGuard | None = None
        owned_reset_source: _OwnedResetSource | None = None
        try:
            repository = _canonical_path(request.repository_root, directory=True)
            transaction = _canonical_path(request.transaction_root, directory=True)
            catalog_path = _canonical_path(request.catalog_path, directory=False)
            catalog_root = _canonical_path(request.catalog_source_root, directory=True)
            private_root = _canonical_path(request.private_diff_root, directory=True)
            prohibited = tuple(
                _canonical_path(path, directory=True) for path in request.prohibited_roots
            )
            mandatory = (
                repository, transaction, catalog_root,
                Path("/run/wildstone"), Path("/run/secrets"),
                Path("/srv/wildstone/config/platform/arcane"),
                Path("/srv/wildstone/platform/arcane"),
                Path("/srv/wildstone/private/catalog-source-custody"),
                Path("/srv/wildstone/data"), Path("/var/lib/docker/volumes"),
            )
            if (
                stat.S_IMODE(private_root.stat().st_mode) != 0o700
                or private_root.stat().st_uid != os.geteuid()
                or any(_overlap(private_root, root) for root in (*mandatory, *prohibited))
            ):
                raise _action_refused()
            namespace = _ProjectsNamespace.open(repository, budget)
            old_commit, _old_tree, _status = _clean_git_baseline(
                namespace.repository_fd, budget, preparation=True,
            )
            if request.project_name not in namespace.children:
                raise _action_refused()
            old_fd = namespace.open_child(request.project_name)
            try:
                old_inventory = inventory_project_files(
                    repository / "projects" / request.project_name,
                    root_descriptor=old_fd, operation_budget=budget,
                )
            finally:
                os.close(old_fd)

            reset_root = private_root.parent / ("custody-reset-" + secrets.token_hex(16))
            reset_root.mkdir(mode=0o700)
            source_root = reset_root / "source"
            source_root.mkdir(mode=0o700)
            allowlist = reset_root / "allowlist"
            catalog_ref: CatalogReference | None
            source_inventory: tuple[PlanFile, ...]
            new_identity: dict[str, str]

            if type(request.source) is GitResetSource:
                commit = request.source.commit
                object_format = _git_text(
                    namespace.repository_fd, ("rev-parse", "--show-object-format"), budget,
                )
                oid_length = {"sha1": 40, "sha256": 64}.get(object_format)
                if oid_length is None or re.fullmatch(
                    rf"[0-9a-f]{{{oid_length}}}", commit,
                ) is None:
                    raise _action_refused()
                if _git_text(
                    namespace.repository_fd, ("cat-file", "-t", commit), budget,
                ) != "commit":
                    raise _action_refused()
                # Reset sources must be retained history of the current authority,
                # not merely dangling or supplied revision expressions.
                _git_command(
                    namespace.repository_fd,
                    ("merge-base", "--is-ancestor", commit, old_commit), budget,
                )
                prefix = f"projects/{request.project_name}/"
                raw_tree = _git_command(
                    namespace.repository_fd,
                    ("ls-tree", "-rz", "--full-tree", commit, "--", prefix[:-1]), budget,
                )
                extracted: list[PlanFile] = []
                for record in raw_tree.split(b"\0"):
                    if not record:
                        continue
                    metadata, encoded_path = record.split(b"\t", 1)
                    mode, kind, object_id = metadata.split(b" ", 2)
                    path = encoded_path.decode("utf-8")
                    if kind != b"blob" or mode not in {b"100644", b"100755"} or not path.startswith(prefix):
                        raise _action_refused()
                    relative = path[len(prefix):]
                    content = _git_command(
                        namespace.repository_fd,
                        ("cat-file", "blob", object_id.decode("ascii")), budget,
                    )
                    if _prohibited_definition(relative, content):
                        raise _action_refused()
                    extracted.append(PlanFile(relative, mode == b"100755", content, 0o600))
                if not extracted:
                    raise _action_refused()
                source_inventory = tuple(sorted(extracted, key=lambda item: item.path))
                new_identity = {"commit": commit, "kind": "git"}
            else:
                authority = ownership.CatalogAuthoritySnapshot.capture(
                    catalog_path, catalog_root, budget,
                )
                reference = request.source.reference
                matches = [entry for entry in authority.catalog.projects if (
                    entry.catalog_project_id, entry.catalog_project_version,
                    entry.catalog_project_digest,
                ) == (reference.id, reference.version, reference.digest)]
                if len(matches) != 1:
                    raise _action_refused()
                render_bindings = candidate_render_bindings_from_inventory(
                    request.service_id,
                    request.observing_host,
                    old_inventory,
                )
                rendered = render_catalog_project(
                    matches[0], render_bindings,
                    Path("/"), source_loader=authority.source_loader,
                    private_root=reset_root, operation_budget=budget,
                )
                require_reviewed_installation_policy(
                    old_inventory, rendered.inventory,
                )
                source_inventory = tuple(
                    PlanFile(item.path, item.executable, item.content, 0o600)
                    for item in rendered.inventory
                )
                new_identity = {
                    "catalog_digest": reference.digest, "catalog_id": reference.id,
                    "catalog_version": reference.version, "kind": "catalog",
                }

            metadata_items = [
                item for item in source_inventory if item.path == "project.metadata.json"
            ]
            if len(metadata_items) != 1:
                raise _action_refused()
            metadata = load_bounded_json(metadata_items[0].content)
            raw_catalog = metadata.get("catalog") if isinstance(metadata, dict) else object()
            if raw_catalog is None:
                catalog_ref = None
            elif isinstance(raw_catalog, dict) and set(raw_catalog) == {"id", "version", "digest"}:
                catalog_ref = CatalogReference(
                    raw_catalog["id"], raw_catalog["version"], raw_catalog["digest"],
                )
            else:
                raise _action_refused()
            if type(request.source) is CatalogResetSource and catalog_ref != request.source.reference:
                raise _action_refused()

            derived = (
                *_derived_application_roots(old_inventory, request.project_name),
                *_derived_application_roots(source_inventory, request.project_name),
            )
            if any(_overlap(private_root, root) for root in (*mandatory, *prohibited, *derived)):
                raise _action_refused()

            for item in source_inventory:
                if _prohibited_definition(item.path, item.content):
                    raise _action_refused()
                _write_reset_file(source_root, item.path, item.content, item.executable)
            source_fd = os.open(source_root, _OPEN_DIRECTORY)
            try:
                validated_source = inventory_project_files(
                    source_root, root_descriptor=source_fd, operation_budget=budget,
                )
            finally:
                os.close(source_fd)
            if tuple(
                (item.path, item.executable, item.content) for item in validated_source
            ) != tuple(
                (item.path, item.executable, item.content) for item in source_inventory
            ):
                raise _action_refused()
            allowlist.write_text(
                "".join(
                    item.path + "\n" for item in source_inventory
                    if not (catalog_ref is not None and item.path == "compose.fixture.env")
                ),
                encoding="utf-8",
            )
            allowlist.chmod(0o600)
            with allowlist.open("rb") as stream:
                os.fsync(stream.fileno())
            diff_raw = _private_diff_document(
                old_commit, new_identity, old_inventory, source_inventory,
            )
            evidence = _write_private_diff(private_root, diff_raw)
            reset_guard = _ResetAncestryGuard.capture(
                (
                    private_root, reset_root, evidence.path, source_root, allowlist,
                    *(source_root / item.path for item in source_inventory),
                ),
                tuple(dict.fromkeys((*mandatory, *prohibited, *derived))),
                evidence, budget,
            )
            owned_reset_source = _OwnedResetSource.capture(reset_root, budget)
            namespace.close(); namespace = None
            publication_plan = self.prepare(PublicationRequest(
                source_directory=source_root,
                project_name=request.project_name,
                service_id=request.service_id,
                known_hosts=request.known_hosts,
                observing_host=request.observing_host,
                catalog_ref=catalog_ref,
                catalog_path=catalog_path,
                catalog_source_root=catalog_root,
                allowlist=allowlist,
                repository_root=repository,
                transaction_root=transaction,
                action_intent=intent,
                _reset_capability=_RESET_CAPABILITY,
            ), _operation_budget=budget)
            object.__setattr__(publication_plan, "_reset_guard", reset_guard)
            reset_guard = None
            object.__setattr__(publication_plan, "_owned_reset_source", owned_reset_source)
            owned_reset_source = None
            if publication_plan._prepared_head != old_commit:
                publication_plan.cleanup()
                publication_plan = None
                raise _action_refused()
            return CustodyPlan(intent, publication_plan, evidence, reset_root)
        except PublicationError as exc:
            if publication_plan is not None:
                publication_plan.cleanup()
            if reset_guard is not None:
                reset_guard.close()
            if owned_reset_source is not None:
                owned_reset_source.close()
            if str(exc) in {"custody action refused", "publication preparation recovery required"}:
                raise
            raise _action_refused(exc)
        except (OSError, ValueError, TypeError, UnicodeError, ValidationError) as exc:
            if publication_plan is not None:
                publication_plan.cleanup()
            if reset_guard is not None:
                reset_guard.close()
            if owned_reset_source is not None:
                owned_reset_source.close()
            raise _action_refused(exc)
        except BaseException:
            if publication_plan is not None:
                publication_plan.cleanup()
            if reset_guard is not None:
                reset_guard.close()
            if owned_reset_source is not None:
                owned_reset_source.close()
            raise
        finally:
            if namespace is not None:
                namespace.close()
            if reset_guard is not None:
                reset_guard.close()
            if owned_reset_source is not None:
                owned_reset_source.close()

    def _transition(self, plan: PublicationPlan, phase: str, *, create: bool = False) -> None:
        self._fault("before_phase_" + phase, plan)
        self._fault("before_phase_" + phase + "_journal_write", plan)
        _write_journal(plan, phase, create=create, fault=self._fault)
        self._fault("after_phase_" + phase + "_journal_write", plan)
        self._fault("after_phase_" + phase, plan)

    def _read_back(
        self, plan: PublicationPlan, pre_head: str, pre_tree: str,
        expected_changed: tuple[str, ...],
        ancestry_failure: BaseException | None = None,
    ) -> PublicationResult:
        budget = plan._operation_budget
        repository_fd = plan._projects_namespace.repository_fd
        head = _git_text(
            repository_fd, ("rev-parse", "--verify", "HEAD^{commit}"), budget,
        )
        if _git_text(repository_fd, ("rev-parse", f"{head}^"), budget) != pre_head:
            raise PublicationRecoveryRequired(plan._session.name)
        parents = _git_text(
            repository_fd, ("rev-list", "--parents", "-n", "1", head), budget,
        ).split()
        if parents != [head, pre_head]:
            raise PublicationRecoveryRequired(plan._session.name)
        commit_identity = _git_command(
            repository_fd,
            ("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce%x00%s", head),
            budget,
        ).rstrip(b"\n")
        expected_identity = (
            b"Wildstone Catalog\0catalog@wildstone.invalid\0"
            b"Wildstone Catalog\0catalog@wildstone.invalid\0"
            + f"catalog: publish {plan.project_name}".encode("ascii")
        )
        if commit_identity != expected_identity:
            raise PublicationRecoveryRequired(plan._session.name)
        if _git_text(
            repository_fd, ("show", "-s", "--format=%T", pre_head), budget,
        ) != pre_tree:
            raise PublicationRecoveryRequired(plan._session.name)
        prefix = f"projects/{plan.project_name}/"
        changed_raw = _git_command(
            repository_fd,
            ("diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", pre_head, head),
            budget,
        )
        try:
            changed = tuple(
                item.decode("utf-8") for item in changed_raw.split(b"\0") if item
            )
        except UnicodeDecodeError as exc:
            raise PublicationRecoveryRequired(plan._session.name) from exc
        if tuple(sorted(changed)) != tuple(sorted(expected_changed)):
            raise PublicationRecoveryRequired(plan._session.name)
        tree_raw = _git_command(
            repository_fd,
            ("ls-tree", "-rz", "--full-tree", head, "--", prefix[:-1]),
            budget,
        )
        observed_modes: dict[str, str] = {}
        observed_contents: dict[str, bytes] = {}
        for record in tree_raw.split(b"\0"):
            if not record:
                continue
            try:
                metadata, encoded_path = record.split(b"\t", 1)
                mode, kind, object_id = metadata.split(b" ", 2)
                path = encoded_path.decode("utf-8")
            except (UnicodeDecodeError, ValueError) as exc:
                raise PublicationRecoveryRequired(plan._session.name) from exc
            if kind != b"blob":
                raise PublicationRecoveryRequired(plan._session.name)
            observed_modes[path] = mode.decode("ascii")
            observed_contents[path] = _git_command(
                repository_fd, ("cat-file", "blob", object_id.decode("ascii")), budget,
            )
        expected_modes = {
            prefix + item.path: "100755" if item.executable else "100644"
            for item in plan.inventory
        }
        if observed_modes != expected_modes:
            raise PublicationRecoveryRequired(plan._session.name)
        expected_contents = {
            prefix + item.path: item.content for item in plan.inventory
        }
        if observed_contents != expected_contents:
            raise PublicationRecoveryRequired(plan._session.name)
        published_tree = _git_text(
            repository_fd, ("show", "-s", "--format=%T", head), budget,
        )
        if _git_text(repository_fd, ("write-tree",), budget) != published_tree:
            raise PublicationRecoveryRequired(plan._session.name)
        if _git_command(
            repository_fd,
            _STATUS_ARGUMENTS,
            budget,
        ):
            raise PublicationRecoveryRequired(plan._session.name)
        ancestry_failure = _defer_reset_guard_failure(plan, ancestry_failure)

        known_hosts = plan._session.path / "known-hosts.readback.json"
        raw_hosts = (
            json.dumps(
                {"hosts": {key: list(value) for key, value in plan._known_hosts},
                 "schema_version": 1},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ) + "\n"
        ).encode("utf-8")
        # The session is sealed after preparation. Temporarily permit creation
        # through its retained descriptor, then restore its exact private mode.
        budget.charge_durable_inspection()
        os.fchmod(plan._session.session_fd, 0o700)
        descriptor = -1
        try:
            budget.charge_file_operation()
            budget.ensure_filesystem_bytes(len(raw_hosts))
            budget.charge_namespace_entry()
            descriptor = os.open(
                "known-hosts.readback.json",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600, dir_fd=plan._session.session_fd,
            )
            written = os.write(descriptor, raw_hosts)
            budget.charge_filesystem_bytes(written)
            budget.charge_durable_inspection()
            os.fsync(descriptor)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            restore_budget = (
                OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS)
                if budget.exhausted() else budget
            )
            restore_budget.charge_durable_inspection()
            os.fchmod(plan._session.session_fd, 0o500)
        try:
            _exact_head_index(repository_fd, budget, head, published_tree)
            self._fault("before_classification_start", plan)
            ancestry_failure = _defer_reset_guard_failure(plan, ancestry_failure)
            self._fault("during_ownership_classification", plan)
            report, exit_code = ownership.build_report(
                ownership.GitRepository(
                    plan._projects_namespace.repository,
                    plan._projects_namespace.repository_fd,
                ),
                Path("/retained/catalog.json"),
                known_hosts,
                plan.observing_host,
                operation_budget=budget,
                catalog_authority=plan._catalog_authority,
            )
        finally:
            cleanup_budget = (
                OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS)
                if budget.exhausted() else budget
            )
            cleanup_budget.charge_durable_inspection()
            os.fchmod(plan._session.session_fd, 0o700)
            try:
                cleanup_budget.charge_namespace_entry()
                os.unlink("known-hosts.readback.json", dir_fd=plan._session.session_fd)
            finally:
                cleanup_budget.charge_durable_inspection()
                os.fchmod(plan._session.session_fd, 0o500)
        plan._projects_namespace._revalidate_paths()
        self._fault("after_classification_start", plan)
        self._fault("before_classification_result", plan)
        self._fault("after_ownership_classification", plan)
        ancestry_failure = _defer_reset_guard_failure(plan, ancestry_failure)
        try:
            _exact_head_index(repository_fd, budget, head, published_tree)
            if _git_command(
                repository_fd,
                _STATUS_ARGUMENTS,
                budget,
            ):
                raise PublicationError("publication refused")
        except PublicationError as exc:
            raise PublicationRecoveryRequired(plan._session.name) from exc
        state = _validated_target_classification(
            report, exit_code,
            project_name=plan.project_name,
            service_id=plan.service_id,
            relative_path=prefix[:-1],
            designated_host=plan.observing_host,
            expected_state=plan.expected_state,
        )
        self._fault("after_classification_result", plan)
        ancestry_failure = _defer_reset_guard_failure(plan, ancestry_failure)
        if ancestry_failure is not None:
            raise PublicationRecoveryRequired(plan._session.name) from ancestry_failure
        return PublicationResult(plan.project_name, head, pre_head, state)

    @staticmethod
    def _recovery_tree_matches(
        parent_fd: int, name: str, document: Mapping[str, object], budget: OperationBudget,
    ) -> bool:
        descriptor = -1
        try:
            descriptor = os.open(name, _OPEN_DIRECTORY, dir_fd=parent_fd)
            inventory = inventory_project_files(
                Path("/retained/project"), root_descriptor=descriptor,
                operation_budget=budget,
            )
            observed = [
                {
                    "path": item.path,
                    "hash": hashlib.sha256(item.content).hexdigest(),
                    "mode": "100755" if item.executable else "100644",
                }
                for item in inventory
            ]
            digest = canonical_project_digest(
                (item.path, item.executable, item.content) for item in inventory
            )
            return (
                observed == document["expected_paths"]
                and digest == document["expected_candidate_digest"]
            )
        except (OSError, ValidationError, ValueError, TypeError):
            return False
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    @staticmethod
    def _recovery_tree_matches_commit(
        repository_fd: int, parent_fd: int, name: str, commit: str,
        project_name: str, budget: OperationBudget,
    ) -> bool:
        prefix = f"projects/{project_name}/"
        raw = _git_command(
            repository_fd,
            ("ls-tree", "-rz", "--full-tree", commit, "--", prefix[:-1]),
            budget,
        )
        expected = []
        try:
            for record in raw.split(b"\0"):
                if not record:
                    continue
                metadata, encoded_path = record.split(b"\t", 1)
                mode, kind, object_id = metadata.split(b" ", 2)
                if kind != b"blob":
                    return False
                content = _git_command(
                    repository_fd, ("cat-file", "blob", object_id.decode("ascii")), budget,
                )
                expected.append({
                    "path": encoded_path.decode("utf-8").removeprefix(prefix),
                    "hash": hashlib.sha256(content).hexdigest(),
                    "mode": mode.decode("ascii"),
                })
            descriptor = os.open(name, _OPEN_DIRECTORY, dir_fd=parent_fd)
        except (OSError, ValueError, UnicodeError):
            return False
        try:
            inventory = inventory_project_files(
                Path("/retained/pre-project"), root_descriptor=descriptor,
                operation_budget=budget,
            )
            observed = [
                {
                    "path": item.path,
                    "hash": hashlib.sha256(item.content).hexdigest(),
                    "mode": "100755" if item.executable else "100644",
                }
                for item in inventory
            ]
            return observed == expected
        except (OSError, ValidationError, ValueError, TypeError):
            return False
        finally:
            os.close(descriptor)

    @staticmethod
    def _read_named_journal(
        directory_fd: int, name: str, budget: OperationBudget,
    ) -> dict[str, object]:
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
            dir_fd=directory_fd,
        )
        try:
            named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            info = os.fstat(descriptor)
            if _object_identity(named) != _object_identity(info):
                raise ValueError
            if (
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid()
                or info.st_size <= 0 or info.st_size > _MAX_JOURNAL_BYTES
            ):
                raise ValueError
            budget.ensure_filesystem_bytes(info.st_size)
            raw = b""
            while len(raw) <= info.st_size:
                chunk = os.read(descriptor, min(65536, info.st_size + 1 - len(raw)))
                if not chunk:
                    break
                raw += chunk
            budget.charge_filesystem_bytes(len(raw))
            if len(raw) != info.st_size:
                raise ValueError
            current = os.fstat(descriptor)
            renamed = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if (
                _object_identity(current) != _object_identity(info)
                or _object_identity(renamed) != _object_identity(info)
            ):
                raise ValueError
            budget.charge_durable_inspection()
            document = _decode_journal(raw)
            budget.charge_validation_object()
            return document
        finally:
            os.close(descriptor)

    @classmethod
    def _read_journal(
        cls, session_fd: int, budget: OperationBudget,
    ) -> dict[str, object]:
        return cls._read_named_journal(session_fd, "journal.json", budget)

    def _recover_postcommit(
        self, request: RecoveryRequest, document: Mapping[str, object],
        namespace: _ProjectsNamespace,
        known_hosts_authority: ownership.KnownHostsAuthoritySnapshot,
        budget: OperationBudget,
    ) -> bool:
        repository_fd = namespace.repository_fd
        pre_head = document["pre_head"]
        head = _git_text(repository_fd, ("rev-parse", "--verify", "HEAD^{commit}"), budget)
        if head == pre_head:
            return False
        if (
            _git_text(repository_fd, ("rev-parse", f"{head}^"), budget) != pre_head
            or _git_text(repository_fd, ("rev-list", "--count", f"{pre_head}..{head}"), budget) != "1"
        ):
            raise PublicationRecoveryRequired(str(document["request_id"]))
        prefix = f"projects/{request.project_name}"
        commit_identity = _git_command(
            repository_fd,
            ("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce%x00%s", head),
            budget,
        ).rstrip(b"\n")
        expected_identity = (
            b"Wildstone Catalog\0catalog@wildstone.invalid\0"
            b"Wildstone Catalog\0catalog@wildstone.invalid\0"
            + f"catalog: publish {request.project_name}".encode("ascii")
        )
        changed_raw = _git_command(
            repository_fd,
            ("diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", pre_head, head),
            budget,
        )
        try:
            changed = tuple(
                item.decode("utf-8") for item in changed_raw.split(b"\0") if item
            )
        except UnicodeDecodeError as exc:
            raise PublicationRecoveryRequired(str(document["request_id"])) from exc
        if (
            commit_identity != expected_identity or not changed
            or any(not item.startswith(prefix + "/") for item in changed)
        ):
            raise PublicationRecoveryRequired(str(document["request_id"]))
        tree = _git_text(repository_fd, ("show", "-s", "--format=%T", head), budget)
        if (
            _git_text(repository_fd, ("write-tree",), budget) != tree
            or _git_command(repository_fd, _STATUS_ARGUMENTS, budget)
            or not self._recovery_tree_matches(
                namespace.projects_fd, request.project_name, document, budget,
            )
        ):
            raise PublicationRecoveryRequired(str(document["request_id"]))
        raw_tree = _git_command(
            repository_fd, ("ls-tree", "-rz", "--full-tree", head, "--", prefix), budget,
        )
        observed = []
        for record in raw_tree.split(b"\0"):
            if not record:
                continue
            metadata, encoded_path = record.split(b"\t", 1)
            mode, kind, object_id = metadata.split(b" ", 2)
            if kind != b"blob":
                raise PublicationRecoveryRequired(str(document["request_id"]))
            path = encoded_path.decode("utf-8")
            content = _git_command(
                repository_fd, ("cat-file", "blob", object_id.decode("ascii")), budget,
            )
            observed.append({
                "path": path.removeprefix(prefix + "/"),
                "hash": hashlib.sha256(content).hexdigest(),
                "mode": mode.decode("ascii"),
            })
        if observed != document["expected_paths"]:
            raise PublicationRecoveryRequired(str(document["request_id"]))

        catalog_authority = ownership.CatalogAuthoritySnapshot.capture(
            request.catalog_path, request.catalog_source_root, budget,
        )
        self._fault("before_classification_start", request)
        report, exit_code = ownership.build_report(
            ownership.GitRepository(request.repository_root, repository_fd),
            request.catalog_path,
            None,
            request.observing_host,
            operation_budget=budget,
            catalog_authority=catalog_authority,
            known_hosts_authority=known_hosts_authority,
        )
        self._fault("after_classification_start", request)
        self._fault("before_classification_result", request)
        _validated_target_classification(
            report, exit_code,
            project_name=request.project_name,
            service_id=document["service_id"],
            relative_path=prefix,
            designated_host=request.observing_host,
            expected_state=document["expected_state"],
        )
        self._fault("after_classification_result", request)
        return True

    def recover(self, request: RecoveryRequest) -> RecoveryResult:
        """Converge one retained journal under the publication root lock."""
        request = _sanitize_recovery_request(request)
        budget = OperationBudget.start(self._operation_limits, clock=self._clock)
        root = None
        namespace = None
        session_fd = -1
        session = None
        try:
            root = _TransactionRoot.open(request.transaction_root)
            with os.scandir(root.descriptor) as entries:
                names = _bounded_entry_names(
                    entries, local_limit=MAX_SIBLING_PROJECTS + 1,
                    operation_budget=budget,
                )
            journal_names = []
            completion_names = []
            for name in names:
                if not name.startswith("publication-"):
                    continue
                if re.fullmatch(r"publication-[0-9a-f]{32}\.journal", name):
                    info = os.stat(name, dir_fd=root.descriptor, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        raise PublicationError("publication recovery refused")
                    completion_names.append(name)
                    continue
                candidate_fd = os.open(name, _OPEN_DIRECTORY, dir_fd=root.descriptor)
                try:
                    try:
                        info = os.stat(
                            "journal.json", dir_fd=candidate_fd, follow_symlinks=False,
                        )
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        raise PublicationError("publication recovery refused")
                    journal_names.append(name)
                finally:
                    os.close(candidate_fd)
            if completion_names:
                if len(completion_names) != 1 or journal_names:
                    raise PublicationError("publication recovery refused")
                marker_name = completion_names[0]
                marker_identity = _object_identity(os.stat(
                    marker_name, dir_fd=root.descriptor, follow_symlinks=False,
                ))
                document = self._read_named_journal(
                    root.descriptor, marker_name, budget,
                )
                if (
                    document["project_name"] != request.project_name
                    or marker_name != "publication-" + document["request_id"] + ".journal"
                ):
                    raise PublicationError("publication recovery refused")
                namespace = _ProjectsNamespace.open(request.repository_root, budget)
                if (
                    document["repository_identity"] != {
                        "device": namespace.repository_identity[0],
                        "inode": namespace.repository_identity[1],
                    }
                    or document["projects_identity"] != {
                        "device": namespace.projects_identity[0],
                        "inode": namespace.projects_identity[1],
                    }
                ):
                    raise PublicationRecoveryRequired(marker_name)
                self._fault("before_host_authority_capture", request)
                known_hosts_authority = ownership.KnownHostsAuthoritySnapshot.capture(
                    request.known_hosts_path, budget,
                )
                known_assignments = known_hosts_authority.mapping()
                if (
                    request.observing_host not in known_assignments
                    or request.project_name not in known_assignments[request.observing_host]
                ):
                    raise PublicationError("publication recovery refused")
                self._fault("after_host_authority_capture", request)
                self._fault("before_journal_cleanup_unlink", request)
                head = _git_text(
                    namespace.repository_fd,
                    ("rev-parse", "--verify", "HEAD^{commit}"), budget,
                )
                if (
                    head == document["pre_head"]
                    or not self._recover_postcommit(
                        request, document, namespace, known_hosts_authority, budget,
                    )
                ):
                    raise PublicationRecoveryRequired(marker_name)
                with os.scandir(root.descriptor) as entries:
                    final_names = _bounded_entry_names(
                        entries, local_limit=2, operation_budget=budget,
                    )
                if final_names != (marker_name,):
                    raise PublicationRecoveryRequired(marker_name)
                if _object_identity(os.stat(
                    marker_name, dir_fd=root.descriptor, follow_symlinks=False,
                )) != marker_identity:
                    raise PublicationRecoveryRequired(marker_name)
                budget.charge_namespace_entry()
                os.unlink(marker_name, dir_fd=root.descriptor)
                budget.charge_durable_inspection()
                os.fsync(root.descriptor)
                try:
                    self._fault("after_journal_cleanup_unlink", request)
                except (KeyboardInterrupt, SystemExit):
                    raise
                except Exception:
                    pass
                return RecoveryResult(request.project_name, "recovered-postcommit")
            if not journal_names:
                return RecoveryResult(request.project_name, "no-journal")
            if len(journal_names) != 1:
                raise PublicationError("publication recovery refused")
            name = journal_names[0]
            session_fd = os.open(name, _OPEN_DIRECTORY, dir_fd=root.descriptor)
            info = os.fstat(session_fd)
            if (
                not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) not in {0o700, 0o500, 0o400}
            ):
                raise PublicationError("publication recovery refused")
            document = self._read_journal(session_fd, budget)
            if (
                document["project_name"] != request.project_name
                or name != "publication-" + document["request_id"]
                or document["session_identity"] != {
                    "device": info.st_dev, "inode": info.st_ino,
                }
            ):
                raise PublicationError("publication recovery refused")
            namespace = _ProjectsNamespace.open(request.repository_root, budget)
            if (
                document["repository_identity"] != {
                    "device": namespace.repository_identity[0],
                    "inode": namespace.repository_identity[1],
                }
                or document["projects_identity"] != {
                    "device": namespace.projects_identity[0],
                    "inode": namespace.projects_identity[1],
                }
            ):
                raise PublicationRecoveryRequired(name)
            self._fault("before_host_authority_capture", request)
            known_hosts_authority = ownership.KnownHostsAuthoritySnapshot.capture(
                request.known_hosts_path, budget,
            )
            known_assignments = known_hosts_authority.mapping()
            if (
                request.observing_host not in known_assignments
                or request.project_name not in known_assignments[request.observing_host]
            ):
                raise PublicationError("publication recovery refused")
            self._fault("after_host_authority_capture", request)
            head = _git_text(
                namespace.repository_fd, ("rev-parse", "--verify", "HEAD^{commit}"), budget,
            )
            if head != document["pre_head"]:
                os.fchmod(session_fd, 0o700)
                if not self._recover_postcommit(
                    request, document, namespace, known_hosts_authority, budget,
                ):
                    raise PublicationRecoveryRequired(name)
                session = _OwnedSession(
                    root, name, session_fd, _namespace_identity(info), budget,
                    fault_injector=self._fault_injector,
                )
                root = None
                session_fd = -1
                session.cleanup()
                return RecoveryResult(request.project_name, "recovered-postcommit")

            index_tree = _git_text(namespace.repository_fd, ("write-tree",), budget)
            statuses = _status_paths(
                _git_command(namespace.repository_fd, _STATUS_ARGUMENTS, budget)
            )
            prefix = f"projects/{request.project_name}"
            if any(not path.startswith(prefix + "/") for _code, path in statuses):
                raise PublicationRecoveryRequired(name)
            if index_tree != document["pre_index_tree"] and not statuses:
                raise PublicationRecoveryRequired(name)
            os.fchmod(session_fd, 0o700)
            private_projects_fd = os.open("projects", _OPEN_DIRECTORY, dir_fd=session_fd)
            try:
                public_exact = self._recovery_tree_matches(
                    namespace.projects_fd, request.project_name, document, budget,
                )
                private_exact = self._recovery_tree_matches(
                    private_projects_fd, request.project_name, document, budget,
                )
                quarantine_exact = self._recovery_tree_matches(
                    private_projects_fd, "quarantine-project", document, budget,
                )
                previous_exists = False
                try:
                    previous_info = os.stat(
                        "previous-project", dir_fd=private_projects_fd,
                        follow_symlinks=False,
                    )
                    previous_exists = stat.S_ISDIR(previous_info.st_mode)
                except FileNotFoundError:
                    pass
                pre_has_project = bool(_git_command(
                    namespace.repository_fd,
                    ("ls-tree", "-r", "--name-only", document["pre_head"], "--", prefix),
                    budget,
                ))
                public_pre = pre_has_project and self._recovery_tree_matches_commit(
                    namespace.repository_fd, namespace.projects_fd,
                    request.project_name, str(document["pre_head"]),
                    request.project_name, budget,
                )
                os.fchmod(private_projects_fd, 0o700)
                if public_exact:
                    public_fd = os.open(
                        request.project_name, _OPEN_DIRECTORY, dir_fd=namespace.projects_fd,
                    )
                    try:
                        os.fchmod(public_fd, 0o700)
                    finally:
                        os.close(public_fd)
                    if quarantine_exact:
                        raise PublicationRecoveryRequired(name)
                    os.rename(
                        request.project_name, "quarantine-project",
                        src_dir_fd=namespace.projects_fd,
                        dst_dir_fd=private_projects_fd,
                    )
                    if self._fault_injector is not None:
                        self._fault_injector("recovery_after_candidate_quarantine", None)
                    quarantine_exact = True
                elif not (private_exact or quarantine_exact or public_pre):
                    raise PublicationRecoveryRequired(name)

                if pre_has_project:
                    if public_pre:
                        if previous_exists:
                            raise PublicationRecoveryRequired(name)
                    elif previous_exists:
                        previous_fd = os.open(
                            "previous-project", _OPEN_DIRECTORY, dir_fd=private_projects_fd,
                        )
                        try:
                            os.fchmod(previous_fd, 0o700)
                        finally:
                            os.close(previous_fd)
                        os.rename(
                            "previous-project", request.project_name,
                            src_dir_fd=private_projects_fd,
                            dst_dir_fd=namespace.projects_fd,
                        )
                        if self._fault_injector is not None:
                            self._fault_injector("recovery_after_previous_restore", None)
                    else:
                        raise PublicationRecoveryRequired(name)
                else:
                    try:
                        os.stat(
                            request.project_name, dir_fd=namespace.projects_fd,
                            follow_symlinks=False,
                        )
                    except FileNotFoundError:
                        pass
                    else:
                        raise PublicationRecoveryRequired(name)

                if private_exact:
                    if quarantine_exact:
                        raise PublicationRecoveryRequired(name)
                    private_fd = os.open(
                        request.project_name, _OPEN_DIRECTORY, dir_fd=private_projects_fd,
                    )
                    try:
                        os.fchmod(private_fd, 0o700)
                    finally:
                        os.close(private_fd)
                    os.rename(
                        request.project_name, "quarantine-project",
                        src_dir_fd=private_projects_fd, dst_dir_fd=private_projects_fd,
                    )
                os.fsync(private_projects_fd)
                os.fsync(namespace.projects_fd)
            finally:
                os.close(private_projects_fd)
            _git_command(
                namespace.repository_fd, ("read-tree", document["pre_index_tree"]), budget,
            )
            if self._fault_injector is not None:
                self._fault_injector("recovery_after_index_restore", None)
            if (
                _git_text(namespace.repository_fd, ("write-tree",), budget)
                != document["pre_index_tree"]
                or _git_command(namespace.repository_fd, _STATUS_ARGUMENTS, budget)
            ):
                raise PublicationRecoveryRequired(name)
            # Seal retained candidate evidence before removing the recovery authority.
            owned = _OwnedSession(
                root, name, session_fd, _namespace_identity(info), budget,
                fault_injector=self._fault_injector,
            )
            owned._quarantine(OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS))
            os.fchmod(session_fd, 0o700)
            try:
                if self._fault_injector is not None:
                    self._fault_injector("before_journal_cleanup_unlink", None)
                os.unlink("journal.json", dir_fd=session_fd)
                if self._fault_injector is not None:
                    self._fault_injector("after_journal_cleanup_unlink", None)
                    self._fault_injector("before_journal_cleanup_dir_fsync", None)
                os.fsync(session_fd)
                if self._fault_injector is not None:
                    self._fault_injector("after_journal_cleanup_dir_fsync", None)
            finally:
                restore_budget = (
                    OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS)
                    if budget.exhausted() else budget
                )
                restore_budget.charge_durable_inspection()
                os.fchmod(session_fd, 0o500)
            session_fd = -1
            root = None
            owned._close()
            return RecoveryResult(request.project_name, "recovered-precommit")
        except PublicationRecoveryRequired:
            if session_fd >= 0:
                try:
                    retained = os.fstat(session_fd)
                    evidence = _OwnedSession(
                        root, name, session_fd, _namespace_identity(retained), budget,
                    )
                    evidence._quarantine(
                        OperationBudget.start(PUBLICATION_CLEANUP_EMERGENCY_LIMITS)
                    )
                except BaseException:
                    try:
                        os.fchmod(session_fd, 0o400)
                    except OSError:
                        pass
            return RecoveryResult(request.project_name, "manual-recovery-required")
        except (OSError, ValueError, TypeError, UnicodeError, ValidationError) as exc:
            raise PublicationError("publication recovery refused") from exc
        finally:
            if namespace is not None:
                namespace.close()
            if session_fd >= 0:
                os.close(session_fd)
            if root is not None:
                root.close()

    def publish(
        self, plan: PublicationPlan, *, _capability: object | None = None,
    ) -> PublicationResult:
        """Publish a prepared plan in one exact local commit and classify it."""
        if type(plan) is not PublicationPlan:
            raise PublicationError("publication refused")
        if (
            type(plan._compose_environment) is not tuple
            or len(plan._compose_environment) > MAX_COLLECTION_ITEMS
            or any(
                type(item) is not tuple
                or len(item) != 2
                or type(item[0]) is not str
                or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item[0]) is None
                or type(item[1]) is not str
                or "\x00" in item[1]
                for item in plan._compose_environment
            )
            or tuple(sorted(plan._compose_environment)) != plan._compose_environment
            or len({key for key, _value in plan._compose_environment})
            != len(plan._compose_environment)
        ):
            raise PublicationError("publication refused")
        if (
            plan._action_intent.action is not CustodyAction.PUBLISH
            and _capability is not _ACTION_PUBLISH_CAPABILITY
        ):
            raise _action_refused()
        budget = plan._operation_budget
        plan._session.fault_injector = self._fault_injector
        namespace = plan._projects_namespace
        repository_fd = namespace.repository_fd
        candidate_fd = -1
        transaction: _PublicationNamespaceTransaction | None = None
        lock_acquired = False
        try:
            try:
                if not plan._session.root.borrowed:
                    fcntl.flock(plan._session.root.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_acquired = True
            except OSError as exc:
                raise PublicationError("publication refused") from exc
            plan._session.root.revalidate()
            with os.scandir(plan._session.root.descriptor) as entries:
                names = _bounded_entry_names(
                    entries, local_limit=2, operation_budget=budget,
                )
            if names != (plan._session.name,):
                raise PublicationRecoveryRequired(plan._session.name)
            namespace.revalidate()
            top = _git_text(repository_fd, ("rev-parse", "--show-toplevel"), budget)
            if Path(top) != namespace.repository:
                raise PublicationError("publication refused")
            pre_head, pre_tree, current_status = _clean_git_baseline(repository_fd, budget)
            if (pre_head, pre_tree, current_status) != (
                plan._prepared_head, plan._prepared_index_tree, plan._prepared_status,
            ):
                raise PublicationError("publication refused")
            self._fault("after_preparation_baseline", plan)
            if _clean_git_baseline(repository_fd, budget) != (
                pre_head, pre_tree, current_status,
            ):
                raise PublicationError("publication refused")
            plan._source_snapshot.revalidate()
            candidate_fd = _exact_candidate_inventory(plan)
            compose_bind_guard.verify(
                plan.candidate / "compose.yaml", plan.candidate, plan.destination,
                plan.storage_baseline,
                directory_fds=(plan._session.session_fd,),
                baseline_directory_fd=plan._session.session_fd,
                environment=dict(plan._compose_environment) or None,
                operation_budget=budget,
            )
            plan._source_snapshot.revalidate()
            plan._candidate_snapshot.revalidate()
            _revalidate_plan_evidence(plan)
            namespace.revalidate()
            attribute_records = _git_command(
                repository_fd,
                ("check-attr", "-a", "-z", "--",
                 *(f"projects/{plan.project_name}/{item.path}" for item in plan.inventory)),
                budget,
            ).split(b"\0")
            # Any repository attribute can influence index bytes or pathname
            # semantics (filters, text/eol, encoding, export and future attrs).
            if any(attribute_records):
                raise PublicationError("publication refused")
            old_inventory = None
            if plan.project_name in namespace.children:
                old_fd = namespace.open_child(plan.project_name)
                try:
                    old_inventory = inventory_project_files(
                        plan.destination, root_descriptor=old_fd,
                        operation_budget=budget,
                    )
                finally:
                    os.close(old_fd)
                if tuple(
                    (item.path, item.executable, item.content) for item in old_inventory
                ) == tuple(
                    (item.path, item.executable, item.content) for item in plan.inventory
                ):
                    raise PublicationError("publication refused")
            old_map = {} if old_inventory is None else {
                item.path: (item.executable, item.content) for item in old_inventory
            }
            new_map = {
                item.path: (item.executable, item.content) for item in plan.inventory
            }
            expected_changed = tuple(
                f"projects/{plan.project_name}/{path}"
                for path in sorted(set(old_map) | set(new_map))
                if old_map.get(path) != new_map.get(path)
            )
            def cleanup_after_result(result: PublicationResult) -> None:
                if plan._reset_guard is None and plan._adoption_evidence is None:
                    plan.cleanup()
                    return
                def verify_completed_custody() -> None:
                    repository_fd = plan._projects_namespace.repository_fd
                    head = _git_text(
                        repository_fd,
                        ("rev-parse", "--verify", "HEAD^{commit}"), budget,
                    )
                    if (
                        head != result.commit
                        or _git_text(
                            repository_fd, ("rev-parse", f"{head}^"), budget,
                        ) != result.parent_commit
                    ):
                        raise PublicationRecoveryRequired(plan._session.name)
                    committed_tree = _git_text(
                        repository_fd, ("show", "-s", "--format=%T", head), budget,
                    )
                    _exact_head_index(
                        repository_fd, budget, result.commit, committed_tree,
                    )
                    plan._projects_namespace._revalidate_paths()
                    destination_fd = os.open(
                        plan.project_name, _OPEN_DIRECTORY,
                        dir_fd=plan._projects_namespace.projects_fd,
                    )
                    try:
                        observed = inventory_project_files(
                            plan.destination, root_descriptor=destination_fd,
                            operation_budget=budget,
                        )
                    finally:
                        os.close(destination_fd)
                    if tuple(
                        (item.path, item.executable, item.content) for item in observed
                    ) != tuple(
                        (item.path, item.executable, item.content) for item in plan.inventory
                    ):
                        raise PublicationRecoveryRequired(plan._session.name)
                plan.cleanup(verify_completed_custody)
            self._fault("before_namespace_publication", plan)
            if _clean_git_baseline(repository_fd, budget) != (
                pre_head, pre_tree, current_status,
            ):
                raise PublicationError("publication refused")
            self._transition(plan, "prepared", create=True)
            self._transition(plan, "candidate-verified")
            self._transition(plan, "publication-started")
            transaction = _PublicationNamespaceTransaction(plan)
            namespace_boundary = (
                "namespace_noreplace" if plan._destination_snapshot is None
                else "namespace_exchange"
            )
            def before_namespace_syscall():
                self._fault("before_" + namespace_boundary, plan)
                if self._before_publish_rename_hook is not None:
                    self._before_publish_rename_hook()
                _revalidate_plan_evidence(plan)
            def after_namespace_syscall():
                self._fault("after_" + namespace_boundary, plan)
                if self._after_publish_rename_hook is not None:
                    self._after_publish_rename_hook()
            def before_namespace_rollback():
                self._fault("before_namespace_rollback", plan)
                if self._before_publish_rollback_hook is not None:
                    self._before_publish_rollback_hook()
            def after_namespace_rollback():
                self._fault("after_namespace_rollback", plan)
                if self._after_publish_rollback_hook is not None:
                    self._after_publish_rollback_hook()
            _publish_inventory(
                transaction,
                before_rename_hook=before_namespace_syscall,
                after_rename_hook=after_namespace_syscall,
                before_rollback_hook=before_namespace_rollback,
                after_rollback_hook=after_namespace_rollback,
            )
            self._transition(plan, "files-published")
            self._fault("after_namespace_publication", plan)
            _revalidate_plan_evidence(plan)
            _exact_head_index(repository_fd, budget, pre_head, pre_tree)
            pathspec = f"projects/{plan.project_name}"
            self._fault("before_staging_add", plan)
            _git_command(repository_fd, ("add", "--", pathspec), budget)
            self._fault("after_staging_add", plan)
            self._fault("after_exact_path_staging", plan)
            self._fault("before_index_verification", plan)
            cached_raw = _git_command(
                repository_fd,
                ("diff", "--cached", "--name-only", "--no-renames", "-z"), budget,
            )
            try:
                cached = tuple(
                    item.decode("utf-8") for item in cached_raw.split(b"\0") if item
                )
            except UnicodeDecodeError as exc:
                raise PublicationRecoveryRequired(plan._session.name) from exc
            prefix = pathspec + "/"
            expected = expected_changed
            if tuple(sorted(cached)) != tuple(sorted(expected)):
                raise PublicationRecoveryRequired(plan._session.name)
            staged_status_raw = _git_command(
                repository_fd,
                _STATUS_ARGUMENTS,
                budget,
            )
            statuses = _status_paths(staged_status_raw)
            if (
                len(statuses) != len(expected)
                or any(
                    code[1:] != b" " or code[:1] not in {b"A", b"M", b"D"}
                    or path not in expected
                    for code, path in statuses
                )
            ):
                raise PublicationRecoveryRequired(plan._session.name)
            staged_tree = _git_text(repository_fd, ("write-tree",), budget)
            plan._source_snapshot.revalidate()
            if transaction.classify() not in {
                _PublicationNamespaceState.EXACT_NEW_MOVE,
                _PublicationNamespaceState.COMMITTED_DESTINATION,
            }:
                raise PublicationRecoveryRequired(plan._session.name)
            self._fault("after_index_verification", plan)
            _revalidate_plan_evidence(plan)
            self._transition(plan, "index-verified")
            if self._before_commit_hook is not None:
                self._before_commit_hook()
            _revalidate_plan_evidence(plan)
            destination_fd = os.open(
                plan.project_name, _OPEN_DIRECTORY,
                dir_fd=namespace.projects_fd,
            )
            try:
                destination_inventory = inventory_project_files(
                    plan.destination, root_descriptor=destination_fd,
                    operation_budget=budget,
                )
            finally:
                os.close(destination_fd)
            if tuple(
                (item.path, item.executable, item.content)
                for item in destination_inventory
            ) != tuple(
                (item.path, item.executable, item.content) for item in plan.inventory
            ):
                raise PublicationRecoveryRequired(plan._session.name)
            self._fault("before_commit_preflight", plan)
            if (
                _git_text(repository_fd, ("rev-parse", "HEAD^{commit}"), budget) != pre_head
                or _git_text(repository_fd, ("write-tree",), budget) != staged_tree
                or _git_command(
                    repository_fd,
                    ("diff", "--cached", "--name-only", "--no-renames", "-z"), budget,
                ) != cached_raw
                or _git_command(
                    repository_fd,
                    _STATUS_ARGUMENTS,
                    budget,
                ) != staged_status_raw
                or _git_command(repository_fd, ("ls-files", "-u", "-z"), budget)
            ):
                raise PublicationRecoveryRequired(plan._session.name)
            self._transition(plan, "commit-attempted")
            try:
                self._fault("before_commit_launch", plan)
                _revalidate_plan_evidence(plan)
                _git_command(
                    repository_fd,
                    ("commit", "--only", "--no-verify", "--no-gpg-sign", "-m",
                     f"catalog: publish {plan.project_name}", "--", pathspec),
                    budget, commit_environment=True,
                )
                self._fault("after_commit_launch", plan)
                self._fault("before_commit_response", plan)
                self._fault("commit_response", plan)
                self._fault("after_commit_response", plan)
                ancestry_failure = _defer_reset_guard_failure(plan)
            except BaseException:
                # Git may have durably created the commit before its response was
                # lost. Resolve only from exact HEAD/tree/blob read-back and
                # never retry the commit syscall.
                self._fault("before_postcommit_readback", plan)
                ancestry_failure = _defer_reset_guard_failure(plan)
                result = self._read_back(
                    plan, pre_head, pre_tree, expected_changed, ancestry_failure,
                )
                self._fault("after_postcommit_readback", plan)
                _revalidate_plan_evidence(plan)
                self._transition(plan, "commit-verified")
                self._transition(plan, "classification-verified")
                _revalidate_plan_evidence(plan)
                _revalidate_plan_evidence(plan)
                cleanup_after_result(result)
                return result
            plan._source_snapshot.revalidate()
            if transaction.classify() not in {
                _PublicationNamespaceState.EXACT_NEW_MOVE,
                _PublicationNamespaceState.COMMITTED_DESTINATION,
            }:
                raise PublicationRecoveryRequired(plan._session.name)
            if self._after_commit_hook is not None:
                try:
                    self._after_commit_hook()
                except BaseException:
                    # A missing process response is classified from durable Git
                    # reality; the commit syscall is never retried blindly.
                    pass
            try:
                self._fault("after_commit_before_readback", plan)
            except BaseException:
                pass
            self._transition(plan, "commit-verified")
            self._fault("before_postcommit_readback", plan)
            ancestry_failure = _defer_reset_guard_failure(plan, ancestry_failure)
            result = self._read_back(
                plan, pre_head, pre_tree, expected_changed, ancestry_failure,
            )
            self._fault("after_postcommit_readback", plan)
            _revalidate_plan_evidence(plan)
            self._transition(plan, "classification-verified")
            _revalidate_plan_evidence(plan)
            _revalidate_plan_evidence(plan)
            cleanup_after_result(result)
            return result
        except PublicationRecoveryRequired:
            raise
        except PublicationError as exc:
            if (
                _journal_exists(plan)
                or transaction is not None
                and (
                    budget.exhausted()
                    or transaction.classify() is not _PublicationNamespaceState.PRE_MOVE
                )
            ):
                raise PublicationRecoveryRequired(plan._session.name) from exc
            raise
        except (ValidationError, OSError, ValueError, TypeError) as exc:
            if (
                _journal_exists(plan)
                or transaction is not None
                and (
                    budget.exhausted()
                    or transaction.classify() is not _PublicationNamespaceState.PRE_MOVE
                )
            ):
                raise PublicationRecoveryRequired(plan._session.name) from exc
            raise PublicationError("publication refused") from exc
        except BaseException as exc:
            if plan._session.completed:
                raise
            if (
                _journal_exists(plan)
                or transaction is not None
                and (
                    budget.exhausted()
                    or transaction.classify() is not _PublicationNamespaceState.PRE_MOVE
                )
            ):
                raise PublicationRecoveryRequired(plan._session.name) from exc
            raise
        finally:
            if transaction is not None:
                transaction.close()
            if candidate_fd >= 0:
                os.close(candidate_fd)
            if lock_acquired and not plan._session.root.closed:
                fcntl.flock(plan._session.root.descriptor, fcntl.LOCK_UN)

    def prepare(
        self, request: PublicationRequest, *,
        _operation_budget: OperationBudget | None = None,
        _lock_authority: _TransactionRoot | None = None,
    ) -> PublicationPlan:
        try:
            request = _sanitize_request(request)
        except (KeyboardInterrupt, SystemExit):
            raise
        except PublicationError:
            raise
        except Exception as exc:
            raise PublicationError("publication preparation refused") from exc
        if _operation_budget is None:
            operation_budget = OperationBudget.start(
                self._operation_limits, clock=self._clock,
            )
        elif (
            type(_operation_budget) is not OperationBudget
            or request._reset_capability is not _RESET_CAPABILITY
        ):
            raise PublicationError("publication preparation refused")
        else:
            operation_budget = _operation_budget
            operation_budget.check()
        self._last_operation_budget = operation_budget
        source_snapshot: _TreeSnapshot | None = None
        candidate_snapshot: _TreeSnapshot | None = None
        destination_snapshot: _TreeSnapshot | None = None
        owned_session: _OwnedSession | None = None
        transaction_root: _TransactionRoot | None = None
        projects_namespace: _ProjectsNamespace | None = None
        adoption_evidence: _RetainedAdoptionEvidence | None = None
        candidate_fd = -1
        candidate_parent_fd = -1
        try:
            source, allowlist, projects_namespace, transaction_root, destination = _validate_request(
                request, operation_budget, _lock_authority,
            )
            catalog_authority = _load_catalog_authority(request, operation_budget)
            catalog = catalog_authority.catalog
            prepared_head, prepared_index_tree, prepared_status = _clean_git_baseline(
                projects_namespace.repository_fd, operation_budget, preparation=True,
            )
            catalog_entry = None
            rendered_catalog = None
            candidate_bindings = None
            catalog_environment = None
            if request.catalog_ref is not None:
                catalog_entry = next(
                    (
                        entry for entry in catalog.projects
                        if entry.catalog_project_id == request.catalog_ref.id
                        and entry.catalog_project_version == request.catalog_ref.version
                        and entry.catalog_project_digest == request.catalog_ref.digest
                    ),
                    None,
                )
                if catalog_entry is None:
                    raise PublicationError("publication preparation refused")
            source_snapshot = _TreeSnapshot.capture(
                source, operation_budget=operation_budget,
            )
            if catalog_entry is not None:
                source_inventory = inventory_project_files(
                    source, operation_budget=operation_budget,
                )
                source_snapshot.revalidate()
                candidate_bindings = candidate_render_bindings_from_inventory(
                    request.service_id, request.observing_host, source_inventory,
                )
            _bounded_existing_projects(
                projects_namespace, request.project_name, request.service_id,
                request.known_hosts, operation_budget,
            )
            if request.project_name in projects_namespace.children:
                existing_fd = projects_namespace.open_child(request.project_name)
                try:
                    existing_inventory = inventory_project_files(
                        destination, root_descriptor=existing_fd,
                        operation_budget=operation_budget,
                    )
                finally:
                    os.close(existing_fd)
                old_reference = _inventory_provenance(existing_inventory)
                if old_reference != request.catalog_ref:
                    intent = request.action_intent
                    if intent.action is CustodyAction.RESET:
                        if request._reset_capability is not _RESET_CAPABILITY:
                            raise _action_refused()
                    elif intent.action is not CustodyAction.ADOPT:
                        raise _action_refused()
                    else:
                        adoption_evidence = _RetainedAdoptionEvidence.capture(
                            intent.diff_evidence,
                            project=request.project_name, service=request.service_id,
                            host=request.observing_host,
                            old_source=_provenance_source(old_reference),
                            new_source=_provenance_source(request.catalog_ref),
                            budget=operation_budget,
                        )
                elif request.action_intent.action is CustodyAction.ADOPT:
                    raise _action_refused()
            elif request.action_intent.action is CustodyAction.ADOPT:
                raise _action_refused()
            if self._before_session_hook is not None:
                self._before_session_hook()
            transaction_root.revalidate()
            owned_session = _OwnedSession.create(
                transaction_root, operation_budget,
                self._cleanup_hook, self._cleanup_removal_hook,
                self._cleanup_after_remove_hook,
            )
            transaction_root = None
            if self._after_session_hook is not None:
                self._after_session_hook(owned_session.path)
            operation_budget.check()
            try:
                owned_session.root.revalidate()
            except PublicationError as exc:
                raise PublicationRecoveryRequired(owned_session.name) from exc
            session = Path(f"/proc/self/fd/{owned_session.session_fd}")
            if catalog_entry is not None:
                rendered_catalog = render_catalog_project(
                    catalog_entry,
                    candidate_bindings,
                    Path("/"),
                    source_loader=catalog_authority.source_loader,
                    private_root=owned_session.path,
                    private_root_fd=owned_session.session_fd,
                    operation_budget=operation_budget,
                )
                require_reviewed_installation_policy(
                    source_inventory, rendered_catalog.inventory,
                )
                fixture_items = [
                    item for item in rendered_catalog.inventory
                    if item.path == "compose.fixture.env"
                ]
                catalog_environment = compose_fixture_environment_from_inventory(
                    fixture_items,
                )
            candidate_parent = session / "projects"
            operation_budget.charge_namespace_entry()
            os.mkdir("projects", mode=0o700, dir_fd=owned_session.session_fd)
            candidate_parent_fd = os.open(
                "projects", _OPEN_DIRECTORY, dir_fd=owned_session.session_fd,
            )
            candidate = candidate_parent / request.project_name
            try:
                operation_budget.charge_namespace_entry()
                os.mkdir(request.project_name, mode=0o700, dir_fd=candidate_parent_fd)
                candidate_fd = os.open(request.project_name, _OPEN_DIRECTORY, dir_fd=candidate_parent_fd)
            except BaseException:
                os.close(candidate_parent_fd)
                candidate_parent_fd = -1
                raise
            baseline = session / "storage.json"

            compose_bind_guard.preflight(
                source / "compose.yaml", source, destination, baseline,
                baseline_directory_fd=owned_session.session_fd,
                environment=catalog_environment,
                operation_budget=operation_budget,
            )
            if self._after_preflight_hook is not None:
                self._after_preflight_hook(source)
            source_snapshot.revalidate()
            safe_copy.copy_allowlisted(
                source, candidate, allowlist,
                component_hook=self._copy_component_hook,
                file_hook=self._copy_file_hook,
                operation_budget=operation_budget,
            )
            if rendered_catalog is not None:
                fixture_items = [
                    item for item in rendered_catalog.inventory
                    if item.path == "compose.fixture.env"
                ]
                if len(fixture_items) != 1:
                    raise PublicationError("publication preparation refused")
                fixture_fd = os.open(
                    "compose.fixture.env",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600, dir_fd=candidate_fd,
                )
                try:
                    operation_budget.charge_file_operation()
                    operation_budget.ensure_filesystem_bytes(len(fixture_items[0].content))
                    operation_budget.charge_namespace_entry()
                    written = os.write(fixture_fd, fixture_items[0].content)
                    operation_budget.charge_filesystem_bytes(written)
                    operation_budget.charge_durable_inspection()
                    os.fsync(fixture_fd)
                finally:
                    os.close(fixture_fd)
            source_snapshot.revalidate()
            candidate_snapshot = _TreeSnapshot.capture(
                candidate, root_descriptor=candidate_fd,
                operation_budget=operation_budget,
            )
            if self._after_copy_hook is not None:
                self._after_copy_hook(candidate)
            actual_model = _canonical_compose_model(
                candidate, destination, directory_fds=(owned_session.session_fd,),
                environment=catalog_environment,
                operation_budget=operation_budget,
            )
            if self._after_render_hook is not None:
                self._after_render_hook(candidate)
            candidate_snapshot.revalidate()

            inventory = inventory_project_files(
                candidate, root_descriptor=candidate_fd,
                operation_budget=operation_budget,
            )
            candidate_snapshot.revalidate()
            if (
                rendered_catalog is not None
                and request.project_name not in projects_namespace.children
                and tuple(
                    (item.path, item.executable, item.content) for item in inventory
                ) != tuple(
                    (item.path, item.executable, item.content)
                    for item in rendered_catalog.inventory
                )
            ):
                raise PublicationError("publication preparation refused")
            reviewed_models = [item for item in inventory if item.path == "compose.rendered.json"]
            if len(reviewed_models) != 1 or actual_model != reviewed_models[0].content:
                raise PublicationError("publication preparation refused")
            metadata_files = [item for item in inventory if item.path == "project.metadata.json"]
            if len(metadata_files) != 1:
                raise PublicationError("publication preparation refused")
            metadata = ProjectMetadata.from_json(
                metadata_files[0].content, candidate, request.known_hosts,
                project_root_descriptor=candidate_fd,
                project_parent_descriptor=candidate_parent_fd,
                operation_budget=operation_budget,
            )
            candidate_snapshot.revalidate()
            if (
                metadata.project_name != request.project_name
                or metadata.service_id != request.service_id
                or metadata.designated_host != request.observing_host
                or metadata.catalog != request.catalog_ref
            ):
                raise PublicationError("publication preparation refused")
            definitions = tuple(
                item for item in inventory if item.path != "project.metadata.json"
            )
            desired = canonical_project_digest(
                (item.path, item.executable, item.content) for item in definitions
            )
            if metadata.desired_configuration_sha256 != desired:
                raise PublicationError("publication preparation refused")

            # Storage verification is the final pathname-based semantic
            # consumer. The retained candidate snapshot is checked after it.
            if self._before_verify_hook is not None:
                self._before_verify_hook(candidate)
            compose_bind_guard.verify(
                candidate / "compose.yaml", candidate, destination, baseline,
                directory_fds=(owned_session.session_fd,),
                baseline_directory_fd=owned_session.session_fd,
                environment=catalog_environment,
                operation_budget=operation_budget,
            )
            if self._after_verify_hook is not None:
                self._after_verify_hook(candidate)
            candidate_snapshot.revalidate()
            source_snapshot.revalidate()

            if self._before_chmod_hook is not None:
                self._before_chmod_hook(candidate)
            plan_inventory, sealed_snapshot = _make_read_only(
                candidate, candidate_fd, candidate_snapshot,
            )
            candidate_snapshot.close()
            candidate_snapshot = sealed_snapshot
            baseline_fd = os.open(
                "storage.json", _OPEN_FILE, dir_fd=owned_session.session_fd,
            )
            try:
                operation_budget.charge_durable_inspection()
                os.fchmod(baseline_fd, 0o400)
            finally:
                os.close(baseline_fd)
            operation_budget.charge_durable_inspection()
            os.fchmod(candidate_parent_fd, 0o500)
            operation_budget.charge_durable_inspection()
            os.fchmod(owned_session.session_fd, 0o500)
            source_snapshot.revalidate()
            final_snapshot = _TreeSnapshot.capture(
                candidate, root_descriptor=candidate_fd,
                operation_budget=operation_budget,
            )
            try:
                final_snapshot.revalidate()
                if (
                    candidate_snapshot.root_identity != final_snapshot.root_identity
                    or candidate_snapshot.records != final_snapshot.records
                ):
                    raise PublicationError("publication preparation refused")
                final_inventory = inventory_project_files(
                    candidate, root_descriptor=candidate_fd,
                    operation_budget=operation_budget,
                )
                if tuple(
                    (item.path, item.executable, item.content) for item in final_inventory
                ) != tuple(
                    (item.path, item.executable, item.content) for item in plan_inventory
                ):
                    raise PublicationError("publication preparation refused")
            finally:
                final_snapshot.close()
            try:
                owned_session.root.revalidate()
            except PublicationError as exc:
                raise PublicationRecoveryRequired(owned_session.name) from exc
            operator_candidate = owned_session.path / "projects" / request.project_name
            if _namespace_identity(
                os.stat(operator_candidate, follow_symlinks=False)
            ) != _namespace_identity(os.fstat(candidate_fd)):
                raise PublicationRecoveryRequired(owned_session.name)
            if self._before_return_hook is not None:
                self._before_return_hook(operator_candidate)
            projects_namespace.revalidate()
            _bounded_existing_projects(
                projects_namespace, request.project_name, request.service_id,
                request.known_hosts, operation_budget,
            )
            projects_namespace.revalidate()
            operation_budget.check()
            if request.project_name in projects_namespace.children:
                destination_fd = projects_namespace.open_child(request.project_name)
                try:
                    destination_snapshot = _TreeSnapshot.capture(
                        destination, root_descriptor=destination_fd,
                        operation_budget=operation_budget,
                    )
                finally:
                    os.close(destination_fd)
            if _clean_git_baseline(
                projects_namespace.repository_fd, operation_budget, preparation=True,
            ) != (prepared_head, prepared_index_tree, prepared_status):
                raise PublicationError("publication preparation refused")
            if adoption_evidence is not None:
                adoption_evidence.revalidate(operation_budget)
            plan = PublicationPlan(
                request.project_name,
                request.service_id,
                request.observing_host,
                destination,
                operator_candidate,
                owned_session.path / "storage.json",
                plan_inventory,
                None if request.catalog_ref is None else request.catalog_ref.digest,
                desired,
                (
                    "custom" if request.catalog_ref is None
                    else "managed" if rendered_catalog is not None
                    and desired == rendered_catalog.desired_configuration_sha256
                    else "modified"
                ),
                owned_session,
                projects_namespace,
                operation_budget,
                tuple(sorted(request.known_hosts.items())),
                catalog_authority,
                tuple(sorted((catalog_environment or {}).items())),
                source_snapshot,
                candidate_snapshot,
                destination_snapshot,
                prepared_head,
                prepared_index_tree,
                prepared_status,
                request.action_intent,
            )
            object.__setattr__(plan, "_adoption_evidence", adoption_evidence)
            adoption_evidence = None
            owned_session = None
            projects_namespace = None
            source_snapshot = None
            candidate_snapshot = None
            destination_snapshot = None
            return plan
        except PublicationRecoveryRequired as recovery:
            if owned_session is not None:
                try:
                    owned_session.cleanup()
                except PublicationRecoveryRequired as cleanup_recovery:
                    raise cleanup_recovery from recovery
                finally:
                    owned_session = None
            raise
        except PublicationError as exc:
            if owned_session is not None:
                try:
                    owned_session.cleanup()
                except PublicationRecoveryRequired as recovery:
                    raise recovery from exc
                finally:
                    owned_session = None
            raise
        except (
            ValidationError, safe_copy.SafeCopyError, compose_bind_guard.GuardError,
            OSError, TypeError, ValueError, UnicodeError,
        ) as exc:
            if owned_session is not None:
                try:
                    owned_session.cleanup()
                except PublicationRecoveryRequired as recovery:
                    raise recovery from exc
                finally:
                    owned_session = None
            raise PublicationError("publication preparation refused") from exc
        except BaseException as exc:
            if owned_session is not None:
                try:
                    owned_session.cleanup()
                except PublicationRecoveryRequired as recovery:
                    raise recovery from exc
                finally:
                    owned_session = None
            raise
        finally:
            if candidate_fd >= 0:
                os.close(candidate_fd)
            if candidate_parent_fd >= 0:
                os.close(candidate_parent_fd)
            if candidate_snapshot is not None:
                candidate_snapshot.close()
            if destination_snapshot is not None:
                destination_snapshot.close()
            if source_snapshot is not None:
                source_snapshot.close()
            if transaction_root is not None:
                transaction_root.close()
            if projects_namespace is not None:
                projects_namespace.close()
            if adoption_evidence is not None:
                adoption_evidence.close()
