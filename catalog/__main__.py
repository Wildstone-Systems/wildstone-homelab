"""Bounded host-side catalog publication commands."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

from catalog.publication import (
    ActionIntent, CatalogResetSource, CustodyAction, GitResetSource,
    PrivateDiffEvidence, Publication, PublicationRecoveryRequired,
    PublicationRequest, RecoveryRequest, ResetRequest,
)
from catalog.schema import CatalogReference, MAX_PROJECT_FILE_BYTES

# ``platform`` is also a repository directory, so load the approved reporter
# through publication's descriptor-neutral module loader rather than importing a
# second classifier.
from catalog import publication as publication_module


_ERROR = "catalog command refused"
_SOURCE_RECOVERY_ERROR = "catalog source preparation recovery required"
_COMMON = {"--repo", "--catalog", "--known-hosts", "--host"}
_PREPARE_SOURCE = {
    "--repo", "--source", "--allowlist", "--metadata-contract", "--project",
    "--service-id", "--host",
}
_PREPARE = _COMMON | {
    "--project", "--private-root", "--source", "--allowlist",
    "--service-id", "--catalog-source-root", "--action",
}
_ADOPT = {"--adopt-source", "--diff-evidence", "--diff-sha256"}
_RECOVER = _COMMON | {"--project", "--private-root"}
_CATALOG_TUPLE = {"--catalog-id", "--catalog-version", "--catalog-digest"}
_RESET_BASE = _COMMON | {
    "--project", "--private-root", "--service-id", "--catalog-source-root",
    "--private-diff-root",
}
_RESET_REVIEW = {"--diff-evidence", "--diff-sha256"}
_RESET_GIT = {"--reset-commit"}
_HELP = {
    None: "usage: python3 -m catalog <prepare-source|prepare|publish|reset-prepare|reset|recover|status> [exact options]",
    "prepare-source": "usage: python3 -m catalog prepare-source --repo PATH --source PATH --allowlist PATH --metadata-contract PATH --project NAME --service-id ID --host ID",
    "prepare": "usage: python3 -m catalog prepare --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --source PATH --allowlist PATH --service-id ID --catalog-source-root PATH; action: [--action publish] | --action adopt --adopt-source LABEL --diff-evidence PATH --diff-sha256 SHA256; optional catalog: --catalog-id ID --catalog-version VERSION --catalog-digest SHA256",
    "publish": "usage: python3 -m catalog publish --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --source PATH --allowlist PATH --service-id ID --catalog-source-root PATH; action: [--action publish] | --action adopt --adopt-source LABEL --diff-evidence PATH --diff-sha256 SHA256; optional catalog: --catalog-id ID --catalog-version VERSION --catalog-digest SHA256",
    "reset-prepare": "usage: python3 -m catalog reset-prepare --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --service-id ID --catalog-source-root PATH --private-diff-root PATH; source: --reset-commit OID | --catalog-id ID --catalog-version VERSION --catalog-digest SHA256",
    "reset": "usage: python3 -m catalog reset --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --service-id ID --catalog-source-root PATH --private-diff-root PATH; source: --reset-commit OID | --catalog-id ID --catalog-version VERSION --catalog-digest SHA256; review: --diff-evidence PATH --diff-sha256 SHA256",
    "recover": "usage: python3 -m catalog recover --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH",
    "status": "usage: python3 -m catalog status --repo PATH --catalog PATH --known-hosts PATH --host ID",
}


def _parse(arguments: list[str], allowed: set[str]) -> dict[str, str]:
    if len(arguments) != 2 * len(allowed):
        raise ValueError
    values: dict[str, str] = {}
    for index in range(0, len(arguments), 2):
        option = arguments[index]
        value = arguments[index + 1]
        if (
            type(option) is not str
            or type(value) is not str
            or option not in allowed
            or option in values
            or not value
            or value.startswith("-")
            or "\x00" in value
        ):
            raise ValueError
        values[option] = value
    if set(values) != allowed:
        raise ValueError
    return values


def _json(value: object) -> None:
    print(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def _known_hosts(path: Path) -> dict[str, tuple[str, ...]]:
    raw = publication_module.ownership._read_bounded_file(
        path, publication_module.ownership.MAX_MANIFEST_BYTES, "invalid known-host registry",
    )
    return publication_module.ownership._known_hosts(raw)


SOURCE_PREPARATION_FAULT_BOUNDARIES = tuple(
    f"{artifact}_{boundary}"
    for artifact in ("rendered", "metadata", "allowlist")
    for boundary in ("temp_write", "temp_fsync", "install", "dir_fsync")
)


class SourcePreparationRecoveryRequired(RuntimeError):
    """Source evidence was retained because safe cleanup/durability is ambiguous."""


_OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
_OPEN_REGULAR = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)


def _open_absolute_directory(path: Path) -> int:
    absolute = Path(os.path.abspath(path))
    if not absolute.is_absolute():
        raise ValueError
    descriptor = os.open("/", _OPEN_DIRECTORY)
    try:
        for component in absolute.parts[1:]:
            if component in {"", ".", ".."}:
                raise ValueError
            child = os.open(component, _OPEN_DIRECTORY, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _open_child_directory(parent_fd: int, name: str) -> int:
    if not name or name in {".", ".."} or "/" in name or "\x00" in name:
        raise ValueError
    return os.open(name, _OPEN_DIRECTORY, dir_fd=parent_fd)


def _revalidate_child_directory(parent_fd: int, name: str, descriptor: int) -> None:
    named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    retained = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(named.st_mode)
        or _identity(named) != _identity(retained)
    ):
        raise SourcePreparationRecoveryRequired


def _bounded_entry_names(directory_fd: int, maximum: int) -> tuple[str, ...]:
    names: list[str] = []
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            if len(names) >= maximum:
                raise ValueError
            if type(entry.name) is not str or not entry.name:
                raise ValueError
            names.append(entry.name)
    return tuple(names)


def _write_all(descriptor: int, content: bytes) -> None:
    view = memoryview(content)
    offset = 0
    while offset < len(view):
        written = os.write(descriptor, view[offset:])
        if written <= 0:
            raise OSError("short source-preparation write")
        offset += written


def _fsync_file(descriptor: int) -> None:
    os.fsync(descriptor)


def _fsync_directory(descriptor: int) -> None:
    os.fsync(descriptor)


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
        info.st_uid, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _read_exact_descriptor(descriptor: int, maximum: int) -> bytes:
    info_before = os.fstat(descriptor)
    if info_before.st_size > maximum:
        raise ValueError
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = maximum + 1
    while remaining:
        chunk = os.read(descriptor, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    content = b"".join(chunks)
    if len(content) > maximum or _identity(os.fstat(descriptor)) != _identity(info_before):
        raise SourcePreparationRecoveryRequired
    return content


def _read_bounded_regular_path(path: Path, maximum: int) -> bytes:
    parent_fd = _open_absolute_directory(path.parent)
    descriptor = -1
    try:
        descriptor = os.open(path.name, _OPEN_REGULAR, dir_fd=parent_fd)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError
        retained = _identity(info)
        content = _read_exact_descriptor(descriptor, maximum)
        named = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if _identity(named) != retained or _identity(os.fstat(descriptor)) != retained:
            raise SourcePreparationRecoveryRequired
        return content
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent_fd)


def _verify_regular_descriptor(descriptor: int, expected: bytes) -> tuple[int, ...]:
    info = os.fstat(descriptor)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_size != len(expected)
        or _read_exact_descriptor(descriptor, len(expected)) != expected
    ):
        raise ValueError
    return _identity(os.fstat(descriptor))


def _open_verified_final(directory_fd: int, name: str, expected: bytes) -> bool:
    try:
        descriptor = os.open(name, _OPEN_REGULAR, dir_fd=directory_fd)
    except FileNotFoundError:
        return False
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENXIO}:
            raise ValueError from error
        raise
    try:
        _verify_regular_descriptor(descriptor, expected)
        observed = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if _identity(observed) != _identity(os.fstat(descriptor)):
            raise SourcePreparationRecoveryRequired
        return True
    finally:
        os.close(descriptor)


def _cleanup_owned_temp(
    directory_fd: int, name: str, descriptor: int,
    retained_identity: tuple[int, ...], *, exact: bytes | None,
) -> None:
    try:
        current = os.fstat(descriptor)
        named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            _identity(current) != retained_identity
            or _identity(named) != retained_identity
            or (exact is not None and _read_exact_descriptor(descriptor, len(exact)) != exact)
        ):
            raise SourcePreparationRecoveryRequired
        os.unlink(name, dir_fd=directory_fd)
        try:
            _fsync_directory(directory_fd)
        except BaseException as error:
            raise SourcePreparationRecoveryRequired from error
    except FileNotFoundError:
        raise SourcePreparationRecoveryRequired


def _artifact_temp_name(final_name: str, content: bytes, label: str) -> str:
    digest = hashlib.sha256(content).hexdigest()
    if label == "allowlist":
        return f".{final_name}.{digest[:24]}.tmp"
    return f".wildstone-prepare-source.{final_name}.{digest[:24]}.tmp"


def _install_source_artifact(
    directory_fd: int, final_name: str, content: bytes, label: str,
    fault_injector=None,
) -> None:
    if len(content) > MAX_PROJECT_FILE_BYTES:
        raise ValueError
    temp_name = _artifact_temp_name(final_name, content, label)

    if _open_verified_final(directory_fd, final_name, content):
        try:
            temporary = os.open(temp_name, _OPEN_REGULAR, dir_fd=directory_fd)
        except FileNotFoundError:
            temporary = -1
        if temporary >= 0:
            try:
                temporary_identity = _verify_regular_descriptor(temporary, content)
                _cleanup_owned_temp(
                    directory_fd, temp_name, temporary, temporary_identity, exact=content,
                )
            finally:
                os.close(temporary)
        try:
            _fsync_directory(directory_fd)
        except BaseException as error:
            raise SourcePreparationRecoveryRequired from error
        if fault_injector is not None:
            fault_injector(f"{label}_dir_fsync", {"directory_fd": directory_fd})
        return

    created = False
    exposed = False
    descriptor = -1
    retained_identity = None
    try:
        try:
            descriptor = os.open(
                temp_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600, dir_fd=directory_fd,
            )
            created = True
            retained_identity = _identity(os.fstat(descriptor))
            _write_all(descriptor, content)
            retained_identity = _identity(os.fstat(descriptor))
            if fault_injector is not None:
                exposed = True
                fault_injector(f"{label}_temp_write", {
                    "directory_fd": directory_fd, "descriptor": descriptor,
                    "temp_name": temp_name,
                })
            _fsync_file(descriptor)
            retained_identity = _identity(os.fstat(descriptor))
            if fault_injector is not None:
                exposed = True
                fault_injector(f"{label}_temp_fsync", {
                    "directory_fd": directory_fd, "descriptor": descriptor,
                    "temp_name": temp_name,
                })
        except FileExistsError:
            descriptor = os.open(temp_name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory_fd)
            retained_identity = _verify_regular_descriptor(descriptor, content)
            _fsync_file(descriptor)
            if _verify_regular_descriptor(descriptor, content) != retained_identity:
                raise SourcePreparationRecoveryRequired
        if retained_identity is None:
            raise SourcePreparationRecoveryRequired
        if _verify_regular_descriptor(descriptor, content) != retained_identity:
            raise SourcePreparationRecoveryRequired
        named = os.stat(temp_name, dir_fd=directory_fd, follow_symlinks=False)
        if _identity(named) != retained_identity:
            raise SourcePreparationRecoveryRequired
        os.close(descriptor)
        descriptor = -1
        try:
            publication_module._renameat2(
                directory_fd, temp_name, directory_fd, final_name,
                publication_module._RENAME_NOREPLACE,
            )
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOENT}:
                raise
            if not _open_verified_final(directory_fd, final_name, content):
                raise SourcePreparationRecoveryRequired
            try:
                descriptor = os.open(temp_name, _OPEN_REGULAR, dir_fd=directory_fd)
            except FileNotFoundError:
                descriptor = -1
            if descriptor >= 0:
                retained_identity = _verify_regular_descriptor(descriptor, content)
                _cleanup_owned_temp(
                    directory_fd, temp_name, descriptor, retained_identity, exact=content,
                )
                os.close(descriptor)
                descriptor = -1
        if not _open_verified_final(directory_fd, final_name, content):
            raise SourcePreparationRecoveryRequired
        if fault_injector is not None:
            fault_injector(f"{label}_install", {"directory_fd": directory_fd})
        try:
            _fsync_directory(directory_fd)
        except BaseException as error:
            raise SourcePreparationRecoveryRequired from error
        if fault_injector is not None:
            fault_injector(f"{label}_dir_fsync", {"directory_fd": directory_fd})
    except Exception:
        if descriptor >= 0 and retained_identity is not None and created:
            try:
                _cleanup_owned_temp(
                    directory_fd, temp_name, descriptor, retained_identity,
                    exact=content if exposed else None,
                )
            except BaseException as cleanup_error:
                raise SourcePreparationRecoveryRequired from cleanup_error
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _prepare_source(values: dict[str, str], *, _fault_injector=None) -> int:
    source = Path(values["--source"])
    repository = Path(values["--repo"])
    allowlist = Path(values["--allowlist"])
    contract_path = Path(values["--metadata-contract"])
    project = values["--project"]
    service_id = values["--service-id"]
    host = values["--host"]
    raw_paths = (
        values["--source"], values["--repo"], values["--allowlist"],
        values["--metadata-contract"],
    )
    if (
        not all(path.is_absolute() for path in (source, repository, allowlist, contract_path))
        or any(value != os.path.abspath(value) or value.startswith("//") for value in raw_paths)
    ):
        raise ValueError
    source_parent_fd = _open_absolute_directory(source.parent)
    try:
        source_fd = _open_child_directory(source_parent_fd, source.name)
    except BaseException:
        os.close(source_parent_fd)
        raise
    try:
        allowlist_parent_fd = _open_absolute_directory(allowlist.parent)
    except BaseException:
        os.close(source_fd)
        os.close(source_parent_fd)
        raise
    try:
        entries = set(_bounded_entry_names(source_fd, 16))
        allowed_entries = {
            "compose.yaml", "compose.rendered.json", "project.metadata.json",
        }
        if allowlist.parent == source:
            allowed_entries.add(allowlist.name)
        allowed_temp_prefixes = (
            ".wildstone-prepare-source.compose.rendered.json.",
            ".wildstone-prepare-source.project.metadata.json.",
            f".{allowlist.name}.",
        )
        if any(
            entry not in allowed_entries
            and not any(entry.startswith(prefix) and entry.endswith(".tmp") for prefix in allowed_temp_prefixes)
            for entry in entries
        ):
            raise ValueError
        compose_fd = os.open("compose.yaml", _OPEN_REGULAR, dir_fd=source_fd)
        try:
            compose_info = os.fstat(compose_fd)
            if (
                not stat.S_ISREG(compose_info.st_mode)
                or compose_info.st_nlink != 1
                or compose_info.st_uid != os.geteuid()
            ):
                raise ValueError
            compose_identity = _identity(compose_info)
            compose = _read_exact_descriptor(compose_fd, MAX_PROJECT_FILE_BYTES)
        finally:
            os.close(compose_fd)
        budget = publication_module.OperationBudget.start(publication_module.OperationLimits())
        rendered = publication_module._canonical_compose_model(
            source, repository / "projects" / project, operation_budget=budget,
        )
        compose_fd = os.open("compose.yaml", _OPEN_REGULAR, dir_fd=source_fd)
        try:
            if (
                _identity(os.fstat(compose_fd)) != compose_identity
                or _read_exact_descriptor(compose_fd, MAX_PROJECT_FILE_BYTES) != compose
            ):
                raise SourcePreparationRecoveryRequired
        finally:
            os.close(compose_fd)
        desired = publication_module.canonical_project_digest((
            ("compose.rendered.json", False, rendered),
            ("compose.yaml", False, compose),
        ))
        raw_contract = _read_bounded_regular_path(
            contract_path, MAX_PROJECT_FILE_BYTES,
        )
        contract = publication_module.load_bounded_json(raw_contract)
        if type(contract) is not dict:
            raise ValueError
        evidence = contract.get("evidence")
        if (
            contract.get("project_name") != project
            or contract.get("service_id") != service_id
            or contract.get("designated_host") != host
            or contract.get("desired_configuration_sha256") != "$DESIRED_CONFIGURATION_SHA256"
            or contract.get("catalog") is not None
            or type(evidence) is not dict
            or evidence.get("service_id") != service_id
        ):
            raise ValueError
        contract["desired_configuration_sha256"] = desired
        metadata = (
            json.dumps(contract, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory(prefix="wildstone-custom-source-") as temporary:
            validation_root = Path(temporary) / "projects" / project
            validation_root.mkdir(parents=True, mode=0o700)
            (validation_root / "compose.yaml").write_bytes(compose)
            (validation_root / "compose.rendered.json").write_bytes(rendered)
            (validation_root / "project.metadata.json").write_bytes(metadata)
            parsed = publication_module.ProjectMetadata.from_json(
                metadata, validation_root, {host: (project,)}, operation_budget=budget,
            )
        if (
            parsed.project_name != project or parsed.service_id != service_id
            or parsed.designated_host != host or parsed.catalog is not None
            or parsed.desired_configuration_sha256 != desired
        ):
            raise ValueError
        allowlist_raw = b"compose.rendered.json\ncompose.yaml\nproject.metadata.json\n"
        expected_source_entries = {
            "compose.yaml", "compose.rendered.json", "project.metadata.json",
            _artifact_temp_name("compose.rendered.json", rendered, "rendered"),
            _artifact_temp_name("project.metadata.json", metadata, "metadata"),
        }
        if allowlist.parent == source:
            expected_source_entries.update({
                allowlist.name,
                _artifact_temp_name(allowlist.name, allowlist_raw, "allowlist"),
            })
        if not set(_bounded_entry_names(source_fd, 16)).issubset(expected_source_entries):
            raise ValueError
        expected_allowlist_temp = _artifact_temp_name(
            allowlist.name, allowlist_raw, "allowlist",
        )
        if any(
            entry.startswith(f".{allowlist.name}.") and entry.endswith(".tmp")
            and entry != expected_allowlist_temp
            for entry in _bounded_entry_names(allowlist_parent_fd, 4096)
        ):
            raise ValueError
        _revalidate_child_directory(source_parent_fd, source.name, source_fd)
        _install_source_artifact(
            source_fd, "compose.rendered.json", rendered, "rendered", _fault_injector,
        )
        _revalidate_child_directory(source_parent_fd, source.name, source_fd)
        _install_source_artifact(
            source_fd, "project.metadata.json", metadata, "metadata", _fault_injector,
        )
        _revalidate_child_directory(source_parent_fd, source.name, source_fd)
        _install_source_artifact(
            allowlist_parent_fd, allowlist.name, allowlist_raw, "allowlist", _fault_injector,
        )
        _revalidate_child_directory(source_parent_fd, source.name, source_fd)
    finally:
        os.close(allowlist_parent_fd)
        os.close(source_fd)
        os.close(source_parent_fd)
    _json({
        "desired_configuration_sha256": desired,
        "files": ["compose.rendered.json", "compose.yaml", "project.metadata.json"],
        "project": project,
        "result": "source-prepared",
    })
    return 0


def _request(values: dict[str, str]) -> PublicationRequest:
    present_catalog = _CATALOG_TUPLE & set(values)
    if present_catalog and present_catalog != _CATALOG_TUPLE:
        raise ValueError
    reference = None if not present_catalog else CatalogReference(
        values["--catalog-id"], values["--catalog-version"], values["--catalog-digest"],
    )
    action = CustodyAction(values["--action"])
    source = "working-tree" if action is CustodyAction.PUBLISH else values["--adopt-source"]
    evidence = None
    if action is CustodyAction.ADOPT:
        path = Path(values["--diff-evidence"])
        info = path.stat(follow_symlinks=False)
        evidence = PrivateDiffEvidence(
            path, values["--diff-sha256"], publication_module._object_identity(info),
        )
    intent = ActionIntent(
        action, values["--project"], values["--service-id"], values["--host"],
        source, evidence,
    )
    return PublicationRequest(
        source_directory=Path(values["--source"]),
        project_name=values["--project"],
        service_id=values["--service-id"],
        known_hosts=_known_hosts(Path(values["--known-hosts"])),
        observing_host=values["--host"],
        catalog_ref=reference,
        catalog_path=Path(values["--catalog"]),
        catalog_source_root=Path(values["--catalog-source-root"]),
        allowlist=Path(values["--allowlist"]),
        repository_root=Path(values["--repo"]),
        transaction_root=Path(values["--private-root"]),
        action_intent=intent,
    )


def _reset_request(values: dict[str, str]) -> tuple[ActionIntent, ResetRequest]:
    if "--reset-commit" in values:
        if _CATALOG_TUPLE & set(values):
            raise ValueError
        source = GitResetSource(values["--reset-commit"])
        source_name = "git:" + values["--reset-commit"]
    else:
        if (_CATALOG_TUPLE & set(values)) != _CATALOG_TUPLE:
            raise ValueError
        reference = CatalogReference(
            values["--catalog-id"], values["--catalog-version"],
            values["--catalog-digest"],
        )
        source = CatalogResetSource(reference)
        source_name = "catalog:" + ":".join((
            reference.id, reference.version, reference.digest,
        ))
    intent = ActionIntent(
        CustodyAction.RESET, values["--project"], values["--service-id"],
        values["--host"], source_name,
    )
    return intent, ResetRequest(
        project_name=values["--project"], service_id=values["--service-id"],
        observing_host=values["--host"],
        known_hosts=_known_hosts(Path(values["--known-hosts"])),
        source=source, catalog_path=Path(values["--catalog"]),
        catalog_source_root=Path(values["--catalog-source-root"]),
        repository_root=Path(values["--repo"]),
        transaction_root=Path(values["--private-root"]),
        private_diff_root=Path(values["--private-diff-root"]),
        # The approved API derives mandatory and application-data roots from
        # both old and reset inventories; the CLI cannot weaken that set.
        prohibited_roots=(),
    )


def _reviewed_reset_evidence(values: dict[str, str], generated: PrivateDiffEvidence) -> None:
    path = Path(values["--diff-evidence"])
    root = Path(values["--private-diff-root"])
    expected = values["--diff-sha256"]
    if (
        not path.is_absolute() or not root.is_absolute() or path.parent != root
        or len(expected) != 64 or any(value not in "0123456789abcdef" for value in expected)
    ):
        raise ValueError
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid()
            or info.st_size < 1 or info.st_size > 1024 * 1024
        ):
            raise ValueError
        raw = b""
        while len(raw) < info.st_size:
            chunk = os.read(descriptor, info.st_size - len(raw))
            if not chunk:
                raise ValueError
            raw += chunk
        if publication_module._object_identity(os.fstat(descriptor)) != publication_module._object_identity(info):
            raise ValueError
    finally:
        os.close(descriptor)
    generated_raw = generated.path.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest() != expected
        or generated.sha256 != expected or generated_raw != raw
    ):
        raise ValueError


def _recover(values: dict[str, str]) -> int:
    catalog = Path(values["--catalog"])
    result = Publication().recover(RecoveryRequest(
        repository_root=Path(values["--repo"]),
        catalog_path=catalog,
        catalog_source_root=catalog.parent,
        known_hosts_path=Path(values["--known-hosts"]),
        observing_host=values["--host"],
        project_name=values["--project"],
        transaction_root=Path(values["--private-root"]),
    ))
    _json({"project": result.project_name, "result": result.outcome})
    return 2 if result.outcome == "manual-recovery-required" else 0


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == ["--help"]:
        print(_HELP[None])
        return 0
    if len(arguments) == 2 and arguments[1] == "--help" and arguments[0] in _HELP:
        print(_HELP[arguments[0]])
        return 0
    if not arguments or arguments[0] not in {"prepare-source", "prepare", "publish", "reset-prepare", "reset", "recover", "status"}:
        print(_ERROR, file=sys.stderr)
        return 2
    command, remaining = arguments[0], arguments[1:]
    plan = None
    try:
        if command == "prepare-source":
            return _prepare_source(_parse(remaining, _PREPARE_SOURCE))
        if command == "status":
            values = _parse(remaining, _COMMON)
            return publication_module.ownership.main([
                "status", "--repo", values["--repo"],
                "--catalog", values["--catalog"],
                "--known-hosts", values["--known-hosts"],
                "--host-id", values["--host"],
            ])
        if command == "recover":
            return _recover(_parse(remaining, _RECOVER))
        if command in {"reset-prepare", "reset"}:
            option_names = set(remaining[::2])
            source_options = (
                _RESET_GIT if "--reset-commit" in option_names else _CATALOG_TUPLE
            )
            allowed = _RESET_BASE | source_options | (
                _RESET_REVIEW if command == "reset" else set()
            )
            values = _parse(remaining, allowed)
            intent, request = _reset_request(values)
            publication = Publication()
            plan = publication.prepare_reset(intent, request)
            if command == "reset-prepare":
                evidence = plan.diff_evidence
                if evidence is None:
                    raise ValueError
                output = {
                    "diff_evidence": str(evidence.path),
                    "diff_sha256": evidence.sha256,
                    "project": plan.publication.project_name,
                    "result": "reset-prepared",
                }
                cleanup_plan = plan
                plan = None
                cleanup_plan.cleanup()
                _json(output)
                return 0
            if plan.diff_evidence is None:
                raise ValueError
            _reviewed_reset_evidence(values, plan.diff_evidence)
            result = publication.publish_action(plan)
            plan = None
            _json({
                "commit": result.commit, "parent": result.parent_commit,
                "project": result.project_name, "result": "reset",
                "state": result.state,
            })
            return 0
        if "--action" not in remaining[::2]:
            remaining.extend(("--action", "publish"))
        option_names = set(remaining[::2])
        action_value = remaining[remaining.index("--action") + 1]
        if action_value not in {"publish", "adopt"}:
            raise ValueError
        adopt_options = _ADOPT if action_value == "adopt" else set()
        values = _parse(
            remaining,
            _PREPARE | adopt_options
            | (_CATALOG_TUPLE if option_names & _CATALOG_TUPLE else set()),
        )
        publication = Publication()
        request = _request(values)
        if request.action_intent.action is CustodyAction.ADOPT:
            plan = publication.prepare_action(request.action_intent, request)
            publication_plan = plan.publication
        else:
            plan = publication.prepare(request)
            publication_plan = plan
        if command == "prepare":
            evidence = {
                "desired_configuration_sha256": publication_plan.desired_configuration_sha256,
                "project": publication_plan.project_name,
                "result": "prepared",
            }
            cleanup_plan = plan
            plan = None
            cleanup_plan.cleanup()
            _json(evidence)
            return 0
        result = (
            publication.publish_action(plan)
            if request.action_intent.action is CustodyAction.ADOPT
            else publication.publish(plan)
        )
        plan = None
        _json({
            "commit": result.commit,
            "parent": result.parent_commit,
            "project": result.project_name,
            "result": "published",
            "state": result.state,
        })
        return 0
    except BaseException as error:
        if plan is not None and not isinstance(error, PublicationRecoveryRequired):
            try:
                plan.cleanup()
            except BaseException:
                pass
        print(
            _SOURCE_RECOVERY_ERROR
            if isinstance(error, SourcePreparationRecoveryRequired)
            else _ERROR,
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
