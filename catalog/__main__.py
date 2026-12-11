"""Bounded host-side catalog publication commands."""

from __future__ import annotations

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


def _prepare_source(values: dict[str, str]) -> int:
    source = Path(values["--source"])
    repository = Path(values["--repo"])
    allowlist = Path(values["--allowlist"])
    contract_path = Path(values["--metadata-contract"])
    project = values["--project"]
    service_id = values["--service-id"]
    host = values["--host"]
    if not all(path.is_absolute() for path in (source, repository, allowlist, contract_path)):
        raise ValueError
    inventory = publication_module.inventory_project_files(source)
    if len(inventory) != 1 or inventory[0].path != "compose.yaml" or inventory[0].executable:
        raise ValueError
    compose = inventory[0].content
    budget = publication_module.OperationBudget.start(publication_module.OperationLimits())
    rendered = publication_module._canonical_compose_model(
        source, repository / "projects" / project, operation_budget=budget,
    )
    desired = publication_module.canonical_project_digest((
        ("compose.rendered.json", False, rendered),
        ("compose.yaml", False, compose),
    ))
    raw_contract = publication_module.ownership._read_bounded_file(
        contract_path, MAX_PROJECT_FILE_BYTES,
        "invalid custom metadata contract",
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
    outputs = (
        (source / "compose.rendered.json", rendered),
        (source / "project.metadata.json", metadata),
    )
    created: list[Path] = []
    allowlist_fd = os.open(allowlist, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        allowlist_info = os.fstat(allowlist_fd)
        if (
            not stat.S_ISREG(allowlist_info.st_mode)
            or allowlist_info.st_nlink != 1
            or stat.S_IMODE(allowlist_info.st_mode) != 0o600
            or allowlist_info.st_uid != os.geteuid()
            or allowlist_info.st_size != 0
        ):
            raise ValueError
        for path, content in outputs:
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
            )
            try:
                if os.write(descriptor, content) != len(content):
                    raise OSError
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            created.append(path)
        allowlist_raw = b"compose.rendered.json\ncompose.yaml\nproject.metadata.json\n"
        os.ftruncate(allowlist_fd, 0)
        if os.write(allowlist_fd, allowlist_raw) != len(allowlist_raw):
            raise OSError
        os.fsync(allowlist_fd)
    except BaseException:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise
    finally:
        os.close(allowlist_fd)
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
        print(_ERROR, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
