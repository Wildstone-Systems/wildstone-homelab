"""Offline qualification of the real catalog publication lifecycle.

The driver owns one caller-supplied empty root, uses production render,
publication, ownership, backup-evidence, and repository-bundle interfaces, and
removes that root on every exit including ``BaseException``.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Iterator
import urllib.request

_MODULE_ROOT = Path(__file__).resolve().parents[2]
if str(_MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(_MODULE_ROOT))

from catalog.publication import Publication, PublicationError, PublicationRequest
from catalog.render import RenderBindings, canonical_project_digest, render_catalog_project
from catalog.schema import CatalogProject, CatalogReference
from recovery.backup_evidence import validate_backup_evidence
from recovery.secret_custody import RecoveryRunner, snapshot_repository


CHECKOUT = Path(__file__).resolve().parents[2]
_CONCRETE_PATH = type(Path())
_HOST = "host_0123456789abcdef0123456789abcdef"
_SERVICE_MANAGED = "svc_0123456789abcdef0123456789abcdef"
_SERVICE_CUSTOM = "svc_abcdef0123456789abcdef0123456789"
_IMAGE = "docker.io/library/busybox@sha256:" + "1" * 64
_ERROR = "publication qualification refused"
_NETWORK_ERROR = "network disabled"
_MAX_COMMANDS = 96
_MAX_OUTPUT = 4 * 1024 * 1024
_MAX_ENTRIES = 4096
_MAX_BYTES = 64 * 1024 * 1024
_DEADLINE_SECONDS = 90.0
_OWNED_GROUPS: set[int] = set()


class SmokeError(RuntimeError):
    """A fixed, redacted qualification refusal."""


def _refused(cause: BaseException | None = None) -> SmokeError:
    error = SmokeError(_ERROR)
    if cause is not None:
        error.__cause__ = cause
    return error


def _deny_network(*_args: object, **_kwargs: object) -> None:
    raise SmokeError(_NETWORK_ERROR)


@contextmanager
def denied_network() -> Iterator[None]:
    original = (
        socket.socket, socket.create_connection, socket.getaddrinfo,
        urllib.request.urlopen, http.client.HTTPConnection, http.client.HTTPSConnection,
    )
    socket.socket = _deny_network  # type: ignore[assignment]
    socket.create_connection = _deny_network  # type: ignore[assignment]
    socket.getaddrinfo = _deny_network  # type: ignore[assignment]
    urllib.request.urlopen = _deny_network  # type: ignore[assignment]
    http.client.HTTPConnection = _deny_network  # type: ignore[assignment,misc]
    http.client.HTTPSConnection = _deny_network  # type: ignore[assignment,misc]
    try:
        yield
    finally:
        (
            socket.socket, socket.create_connection, socket.getaddrinfo,
            urllib.request.urlopen, http.client.HTTPConnection, http.client.HTTPSConnection,
        ) = original


@contextmanager
def deterministic_environment() -> Iterator[None]:
    keys = {
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
        "TZ": "UTC", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
    }
    previous = {key: os.environ.get(key) for key in keys}
    os.environ.update(keys)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class _Budget:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + _DEADLINE_SECONDS
        self.commands = 0
        self.output = 0
        self.entries = 0
        self.bytes = 0

    def check(self) -> None:
        if time.monotonic() >= self.deadline:
            raise _refused()

    def command(self) -> float:
        self.check()
        self.commands += 1
        if self.commands > _MAX_COMMANDS:
            raise _refused()
        return max(0.1, self.deadline - time.monotonic())

    def charge_output(self, size: int) -> None:
        self.output += size
        if self.output > _MAX_OUTPUT:
            raise _refused()

    def scan(self, root: Path) -> None:
        for path in root.rglob("*"):
            self.check()
            self.entries += 1
            if self.entries > _MAX_ENTRIES:
                raise _refused()
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                self.bytes += info.st_size
                if self.bytes > _MAX_BYTES:
                    raise _refused()


def _retire_group(group: int) -> None:
    try:
        os.killpg(group, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 0.25
    while time.monotonic() < deadline:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            _OWNED_GROUPS.discard(group)
            return
        time.sleep(0.01)
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass
    _OWNED_GROUPS.discard(group)


def _owned_processes() -> tuple[int, ...]:
    live: list[int] = []
    for group in tuple(_OWNED_GROUPS):
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            _OWNED_GROUPS.discard(group)
        else:
            live.append(group)
    return tuple(sorted(live))


def _command(budget: _Budget, cwd: Path, arguments: tuple[str, ...]) -> bytes:
    timeout = budget.command()
    environment = {
        "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false", "GIT_OPTIONAL_LOCKS": "0",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
    }
    process: subprocess.Popen[bytes] | None = None
    group = -1
    try:
        process = subprocess.Popen(
            arguments, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        group = process.pid
        _OWNED_GROUPS.add(group)
        stdout, stderr = process.communicate(timeout=timeout)
        budget.charge_output(len(stdout) + len(stderr))
        if process.returncode != 0:
            raise _refused()
        return stdout
    except subprocess.TimeoutExpired as exc:
        raise _refused(exc)
    except OSError as exc:
        raise _refused(exc)
    finally:
        if group >= 0:
            _retire_group(group)
        if process is not None and process.poll() is None:
            try:
                process.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=0.25)


def _canonical_json(document: object) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _validate_root(value: object) -> Path:
    if type(value) is not _CONCRETE_PATH:
        raise _refused()
    root = value
    assert isinstance(root, Path)
    try:
        if (
            not root.is_absolute() or Path(os.path.abspath(root)) != root
            or root.resolve(strict=True) != root or root.is_symlink()
            or os.path.ismount(root)
        ):
            raise _refused()
        info = root.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or any(root.iterdir()):
            raise _refused()
        if root == Path("/"):
            raise _refused()
        forbidden = (
            Path.home(), CHECKOUT, Path("/srv/wildstone"),
            Path("/etc"), Path("/usr"), Path("/boot"), Path("/proc"),
            Path("/sys"), Path("/dev"), Path("/run"), Path("/root"),
        )
        for protected in forbidden:
            if root == protected or root.is_relative_to(protected) or protected.is_relative_to(root):
                raise _refused()
        # Every existing component was resolved above; reject any lexical alias.
        current = root
        while current != current.parent:
            if current.is_symlink():
                raise _refused()
            current = current.parent
    except SmokeError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise _refused(exc)
    return root


def _git(budget: _Budget, repository: Path, *arguments: str) -> str:
    return _command(budget, repository, ("/usr/bin/git", *arguments)).decode("utf-8").strip()


def _write_inventory(root: Path, inventory: object) -> Path:
    root.mkdir(mode=0o700)
    paths: list[str] = []
    for item in inventory:  # type: ignore[union-attr]
        destination = root / item.path
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination.write_bytes(item.content)
        destination.chmod(0o640)
        paths.append(item.path)
    allowlist = root.parent / ("allowlist-" + os.urandom(8).hex())
    allowlist.write_text("".join(path + "\n" for path in paths if path != "compose.fixture.env"), encoding="utf-8")
    allowlist.chmod(0o600)
    return allowlist


def _catalog_fixture(root: Path) -> tuple[Path, Path, CatalogProject, object]:
    catalog_root = root / ("fixture-catalog-" + os.urandom(8).hex())
    template = catalog_root / "projects" / "render-project"
    shutil.copytree(CHECKOUT / "catalog/fixtures/valid/render-project", template)
    for path in template.rglob("*"):
        if path.is_file():
            path.chmod(0o640)
    compose = template / "compose.yaml"
    compose.write_text(
        compose.read_text(encoding="utf-8").replace(
            "${STATE_PATH:?set by compose.fixture.env}", "/srv/wildstone/apps/render-project/config"
        ).replace("${MEDIA_PATH:?set by compose.fixture.env}", "/srv/fixture-media"),
        encoding="utf-8",
    )
    digest = canonical_project_digest(
        (path.relative_to(template).as_posix(), False, path.read_bytes())
        for path in sorted(template.rglob("*")) if path.is_file()
    )
    entry = CatalogProject("render-project", "1", digest, "projects/render-project", "project.metadata.json")
    catalog_path = catalog_root / "catalog-v1.json"
    catalog_path.write_bytes(_canonical_json({
        "schema_version": 1, "catalog_id": "generic-catalog", "catalog_version": "1",
        "projects": [{
            "catalog_project_id": entry.catalog_project_id,
            "catalog_project_version": entry.catalog_project_version,
            "catalog_project_digest": entry.catalog_project_digest,
            "template_root": entry.template_root, "metadata_template": entry.metadata_template,
        }],
    }))
    catalog_path.chmod(0o600)
    rendered = render_catalog_project(entry, RenderBindings(_SERVICE_MANAGED, _HOST), template)
    return catalog_root, catalog_path, entry, rendered


def _request(
    source: Path, allowlist: Path, project: str, service: str, repository: Path,
    transactions: Path, catalog_path: Path, catalog_root: Path,
    reference: CatalogReference | None, assignments: tuple[str, ...],
) -> PublicationRequest:
    return PublicationRequest(
        source, project, service, {_HOST: assignments}, _HOST, reference,
        catalog_path, catalog_root, allowlist, repository, transactions,
    )


def _custom_source(parent: Path, budget: _Budget) -> tuple[Path, Path]:
    source = parent / ("source-custom-" + os.urandom(8).hex())
    source.mkdir(mode=0o700)
    compose = (
        "name: custom-app\nservices:\n  app:\n"
        f"    image: {_IMAGE}\n    command:\n      - sleep\n      - infinity\n"
        "    expose:\n      - '8080'\n    volumes:\n      - type: bind\n"
        "        source: /srv/wildstone/apps/custom-app/config\n        target: /config\n"
    )
    compose_bytes = compose.encode("utf-8")
    (source / "compose.yaml").write_bytes(compose_bytes)
    rendered_model = _command(
        budget, source,
        ("/usr/bin/docker", "compose", "--project-directory", str(source),
         "-f", str(source / "compose.yaml"), "config", "--format", "json"),
    )
    model_bytes = _canonical_json(json.loads(rendered_model))
    desired = canonical_project_digest((
        ("compose.rendered.json", False, model_bytes), ("compose.yaml", False, compose_bytes),
    ))
    metadata = {
        "schema_version": 1, "service_id": _SERVICE_CUSTOM, "project_name": "custom-app",
        "designated_host": _HOST, "desired_configuration_sha256": desired, "catalog": None,
        "routes": [{"hostname": "custom-app.wildstone.home.arpa", "target_service": "app",
                    "target_port": 8080, "visibility": "household",
                    "homarr": {"label": "Custom app", "visibility": "household"}}],
        "required_mounts": [],
        "persistent_storage": [{"id": "config", "kind": "bind",
                                "source": "/srv/wildstone/apps/custom-app/config", "target": "/config"}],
        "secret_references": [], "health_checks": [{"service": "app", "kind": "compose-health"}],
        "recovery": {"prerequisites": ["configuration", "secret-custody", "application-data"],
                     "restore_order": ["config"], "single_writer": True},
        "backup": {"consistency": "stop", "encryption": "required",
                   "retention": "operator-policy", "artifacts": ["config"]},
        "evidence": {"service_id": _SERVICE_CUSTOM, "configuration_commit": "0" * 40,
                     "latest_restore_evidence": None},
    }
    (source / "compose.yaml").write_bytes(compose_bytes)
    (source / "compose.rendered.json").write_bytes(model_bytes)
    (source / "project.metadata.json").write_bytes(_canonical_json(metadata))
    for path in source.iterdir():
        path.chmod(0o640)
    allowlist = parent / ("allowlist-custom-" + os.urandom(8).hex())
    allowlist.write_text("compose.rendered.json\ncompose.yaml\nproject.metadata.json\n", encoding="utf-8")
    allowlist.chmod(0o600)
    return source, allowlist


def _states(repository: Path, catalog_path: Path, known_hosts: Path) -> dict[str, str]:
    # Use the approved reporter used by the released CLI, not a parallel state model.
    from catalog import publication as publication_module

    report, _code = publication_module.ownership.build_report(repository, catalog_path, known_hosts, _HOST)
    return {record["name"]: record["state"] for record in report["projects"]}


def _qualification(root: Path, budget: _Budget) -> dict[str, object]:
    repository = root / ("config-repository-" + os.urandom(8).hex())
    repository.mkdir(mode=0o700)
    (repository / "projects").mkdir(mode=0o700)
    transactions = root / ("transactions-" + os.urandom(8).hex())
    transactions.mkdir(mode=0o700)
    catalog_root, catalog_path, entry, rendered = _catalog_fixture(root)
    known_hosts = root / ("known-hosts-" + os.urandom(8).hex() + ".json")
    assignments = ("render-project", "custom-app", "pending-app")
    known_hosts.write_bytes(_canonical_json({"schema_version": 1, "hosts": {_HOST: list(assignments)}}))
    known_hosts.chmod(0o600)

    _git(budget, repository, "init", "-q", "-b", "main")
    _git(budget, repository, "config", "user.name", "Qualification")
    _git(budget, repository, "config", "user.email", "qualification@example.invalid")
    (repository / ".sops.yaml").write_text(
        "creation_rules:\n  - path_regex: .*\\.sops\\.json$\n    age: age1genericrecipient\n",
        encoding="utf-8",
    )
    ciphertext = repository / "platform/identity/config.sops.json"
    ciphertext.parent.mkdir(parents=True)
    ciphertext.write_bytes(_canonical_json({
        "document": "ENC[AES256_GCM,data:generic,iv:generic,tag:generic,type:str]",
        "sops": {"age": [{"recipient": "age1genericrecipient", "enc": "generic-ciphertext"}]},
    }))
    custody = repository / "recovery/custody.json"
    custody.parent.mkdir(parents=True)
    custody.write_bytes(_canonical_json({"recipient": "age1genericrecipient", "schema_version": 1}))
    _git(budget, repository, "add", ".sops.yaml", "platform/identity/config.sops.json", "recovery/custody.json")
    _git(budget, repository, "commit", "-q", "-m", "generic configuration authority")

    managed_source = root / ("source-managed-" + os.urandom(8).hex())
    managed_allowlist = _write_inventory(managed_source, rendered.inventory)
    reference = CatalogReference(entry.catalog_project_id, entry.catalog_project_version, entry.catalog_project_digest)
    managed_request = _request(
        managed_source, managed_allowlist, "render-project", _SERVICE_MANAGED,
        repository, transactions, catalog_path, catalog_root, reference, assignments,
    )
    managed = Publication().publish(Publication().prepare(managed_request))
    if managed.state != "managed" or _states(repository, catalog_path, known_hosts)["render-project"] != "managed":
        raise _refused()

    modified_source = root / ("source-modified-" + os.urandom(8).hex())
    shutil.copytree(repository / "projects/render-project", modified_source)
    modified_source.chmod(0o700)
    for path in modified_source.rglob("*"):
        if path.is_dir():
            path.chmod(0o700)
        elif path.is_file():
            path.chmod(0o640)
    (modified_source / "local.json").write_bytes(_canonical_json({"feature": "enabled"}))
    metadata_path = modified_source / "project.metadata.json"
    metadata = json.loads(metadata_path.read_bytes())
    definitions = tuple(
        (path.relative_to(modified_source).as_posix(), False, path.read_bytes())
        for path in sorted(modified_source.rglob("*"))
        if path.is_file() and path.name != "project.metadata.json"
    )
    metadata["desired_configuration_sha256"] = canonical_project_digest(definitions)
    metadata_path.write_bytes(_canonical_json(metadata))
    for path in modified_source.rglob("*"):
        if path.is_file():
            path.chmod(0o640)
    modified_allowlist = root / ("allowlist-modified-" + os.urandom(8).hex())
    modified_allowlist.write_text(
        "".join(item[0] + "\n" for item in definitions if item[0] != "compose.fixture.env")
        + "project.metadata.json\n", encoding="utf-8",
    )
    modified_allowlist.chmod(0o600)
    modified_request = replace(managed_request, source_directory=modified_source, allowlist=modified_allowlist)

    # Observe dirty without changing protected HEAD.
    dirty_root = repository / "projects/render-project"
    dirty_root.chmod(0o700)
    dirty_path = dirty_root / "dirty-candidate.json"
    dirty_path.write_bytes(_canonical_json({"candidate": True}))
    if _states(repository, catalog_path, known_hosts)["render-project"] != "dirty":
        raise _refused()
    dirty_path.unlink()
    dirty_root.chmod(0o500)

    # Observe a coherent pending candidate without staging it.
    pending = repository / "projects/pending-app"
    shutil.copytree(modified_source, pending)
    pending.chmod(0o700)
    for path in pending.rglob("*"):
        if path.is_dir():
            path.chmod(0o700)
        elif path.is_file():
            path.chmod(0o640)
    pending_metadata = json.loads((pending / "project.metadata.json").read_bytes())
    pending_metadata["project_name"] = "pending-app"
    pending_metadata["service_id"] = "svc_11111111111111111111111111111111"
    pending_metadata["catalog"] = None
    pending_metadata["routes"][0]["hostname"] = "pending-app.wildstone.home.arpa"
    pending_metadata["evidence"]["service_id"] = pending_metadata["service_id"]
    (pending / "project.metadata.json").write_bytes(_canonical_json(pending_metadata))
    if _states(repository, catalog_path, known_hosts)["pending-app"] != "pending":
        raise _refused()
    shutil.rmtree(pending)

    # Unrelated staged and untracked state must refuse before publication/index mutation.
    (repository / "unrelated-staged").write_text("generic\n", encoding="utf-8")
    (repository / "unrelated-untracked").write_text("generic\n", encoding="utf-8")
    _git(budget, repository, "add", "unrelated-staged")
    head_before = _git(budget, repository, "rev-parse", "HEAD")
    index_before = _git(budget, repository, "write-tree")
    custom_source, custom_allowlist = _custom_source(root, budget)
    custom_request = _request(
        custom_source, custom_allowlist, "custom-app", _SERVICE_CUSTOM,
        repository, transactions, catalog_path, catalog_root, None, assignments,
    )
    try:
        Publication().prepare(custom_request)
    except PublicationError:
        pass
    else:
        raise _refused()
    if _git(budget, repository, "rev-parse", "HEAD") != head_before or _git(budget, repository, "write-tree") != index_before:
        raise _refused()
    _git(budget, repository, "reset", "-q", "--", "unrelated-staged")
    (repository / "unrelated-staged").unlink()
    (repository / "unrelated-untracked").unlink()

    lost = 0
    def lost_response() -> None:
        nonlocal lost
        lost += 1
        raise OSError("response unavailable")

    custom = Publication(after_commit_hook=lost_response).publish(Publication().prepare(custom_request))
    if custom.state != "custom" or lost != 1 or _states(repository, catalog_path, known_hosts)["custom-app"] != "custom":
        raise _refused()
    if int(_git(budget, repository, "rev-list", "--count", f"{custom.parent_commit}..{custom.commit}")) != 1:
        raise _refused()

    modified = Publication().publish(Publication().prepare(modified_request))
    final_states = _states(repository, catalog_path, known_hosts)
    if modified.state != "modified" or final_states.get("render-project") != "modified" or final_states.get("custom-app") != "custom":
        raise _refused()

    # Commit canonical identifier-only restore evidence for the exact custom commit.
    metadata_bytes = (repository / "projects/custom-app/project.metadata.json").read_bytes()
    evidence_document = {
        "schema_version": 1, "service_id": _SERVICE_CUSTOM,
        "configuration_commit": custom.commit, "observed_at": "2026-12-04T12:34:56Z",
        "backup_artifact_id": "backup-20261204-a1b2c3", "restore_result": "verified",
        "metadata_sha256": hashlib.sha256(metadata_bytes).hexdigest(),
    }
    evidence = repository / "recovery/evidence" / f"{_SERVICE_CUSTOM}.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_bytes(_canonical_json(evidence_document))
    evidence.chmod(0o600)
    validate_backup_evidence(repository, evidence)
    _git(budget, repository, "add", f"recovery/evidence/{_SERVICE_CUSTOM}.json")
    _git(budget, repository, "commit", "-q", "-m", "record generic restore evidence")

    bundle = root / ("configuration-" + os.urandom(8).hex() + ".bundle")
    runner = RecoveryRunner(timeout_seconds=max(5.0, budget.deadline - time.monotonic()), max_output=_MAX_OUTPUT)
    snapshot_repository(repository, bundle, runner)
    if stat.S_IMODE(bundle.stat().st_mode) != 0o600:
        raise _refused()
    restored = root / ("restore-stage-" + os.urandom(8).hex())
    _command(budget, root, ("/usr/bin/git", "clone", "-q", str(bundle), str(restored)))
    restored_evidence = restored / "recovery/evidence" / evidence.name
    restored_evidence.chmod(0o600)
    validated = validate_backup_evidence(restored, restored_evidence)
    if validated.configuration_commit != custom.commit:
        raise _refused()
    if not (restored / ".sops.yaml").is_file() or not (restored / "platform/identity/config.sops.json").is_file():
        raise _refused()
    if json.loads((restored / "recovery/custody.json").read_bytes()) != {"recipient": "age1genericrecipient", "schema_version": 1}:
        raise _refused()
    forbidden = re.compile(r"(?:^|/)(?:application-data|appdata|database|logs?|volumes?|runtime|private-key|payloads?|[^/]*[.]sock)(?:/|$)", re.I)
    restored_paths = [path.relative_to(restored).as_posix() for path in restored.rglob("*") if ".git" not in path.parts]
    if any(forbidden.search(path) for path in restored_paths):
        raise _refused()

    budget.scan(root)
    digests = {
        "bundle": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        "catalog": entry.catalog_project_digest,
        "custom": hashlib.sha256(metadata_bytes).hexdigest(),
    }
    return {
        "bundle": {"mode": "0600", "restored": True, "separation": True},
        "cleanup": {"paths": 0, "processes": 0, "repositories": 0, "worktrees": 0},
        "commits": {"lost_response": lost, "published": 3},
        "digests": digests,
        "result": "pass", "schema_version": 1,
        "skipped_capabilities": ["network-namespace"],
        "states": ["managed", "modified", "custom", "dirty", "pending"],
    }


def _make_removable(root: Path) -> None:
    for directory, names, _files in os.walk(root, topdown=True, followlinks=False):
        current = Path(directory)
        if not current.is_symlink():
            current.chmod(0o700)
        for name in names:
            child = current / name
            try:
                if stat.S_ISDIR(child.lstat().st_mode) and not child.is_symlink():
                    child.chmod(0o700)
            except FileNotFoundError:
                pass


def run(root: object) -> dict[str, object]:
    owned = _validate_root(root)
    budget = _Budget()
    record: dict[str, object] | None = None
    try:
        with denied_network(), deterministic_environment():
            record = _qualification(owned, budget)
        return record
    finally:
        for group in tuple(_OWNED_GROUPS):
            _retire_group(group)
        try:
            if owned.exists():
                _make_removable(owned)
                shutil.rmtree(owned)
        except OSError as exc:
            if record is not None:
                raise _refused(exc)


def _validate_success_record(record: object) -> dict[str, object]:
    if type(record) is not dict or set(record) != {
        "bundle", "cleanup", "commits", "digests", "result", "schema_version",
        "skipped_capabilities", "states",
    }:
        raise _refused()
    if type(record["schema_version"]) is not int or record["schema_version"] != 1 or record["result"] != "pass":
        raise _refused()
    if record["bundle"] != {"mode": "0600", "restored": True, "separation": True}:
        raise _refused()
    if record["cleanup"] != {"paths": 0, "processes": 0, "repositories": 0, "worktrees": 0}:
        raise _refused()
    commits = record["commits"]
    digests = record["digests"]
    if (
        type(commits) is not dict or set(commits) != {"lost_response", "published"}
        or any(type(value) is not int or value < 0 for value in commits.values())
        or type(digests) is not dict or set(digests) != {"bundle", "catalog", "custom"}
        or any(type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None for value in digests.values())
        or record["states"] != ["managed", "modified", "custom", "dirty", "pending"]
        or record["skipped_capabilities"] != ["network-namespace"]
    ):
        raise _refused()
    raw = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if (
        any(character in raw for character in ("/", "\\", "@"))
        or re.search(r"(?i)(?:password|credential|private.key|plaintext|payload|socket|database|token|secret)", raw)
    ):
        raise _refused()
    return record


def encode_success(record: dict[str, object]) -> str:
    validated = _validate_success_record(record)
    return json.dumps(validated, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def main(arguments: list[str] | None = None) -> int:
    if arguments is None:
        import sys
        arguments = sys.argv[1:]
    if arguments:
        return 2
    root = Path(tempfile.mkdtemp(prefix="wildstone-publication-", dir="/var/tmp"))
    try:
        record = run(root)
        evidence_root = os.environ.get("WILDSTONE_CATALOG_EVIDENCE")
        if evidence_root:
            destination = Path(evidence_root)
            destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            output = destination / "publication.json"
            output.write_text(encode_success(record), encoding="utf-8")
            output.chmod(0o600)
        print(encode_success(record), end="")
        return 0
    except (SmokeError, PublicationError, ValueError, OSError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
