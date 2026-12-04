"""Bounded host-side catalog publication commands."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

from catalog.publication import Publication, PublicationRecoveryRequired, PublicationRequest
from catalog.schema import CatalogReference

# ``platform`` is also a repository directory, so load the approved reporter
# through publication's descriptor-neutral module loader rather than importing a
# second classifier.
from catalog import publication as publication_module


_ERROR = "catalog command refused"
_COMMON = {"--repo", "--catalog", "--known-hosts", "--host"}
_PREPARE = _COMMON | {
    "--project", "--private-root", "--source", "--allowlist",
    "--service-id", "--catalog-source-root",
}
_RECOVER = _COMMON | {"--project", "--private-root"}
_CATALOG_TUPLE = {"--catalog-id", "--catalog-version", "--catalog-digest"}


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


def _request(values: dict[str, str]) -> PublicationRequest:
    present_catalog = _CATALOG_TUPLE & set(values)
    if present_catalog and present_catalog != _CATALOG_TUPLE:
        raise ValueError
    reference = None if not present_catalog else CatalogReference(
        values["--catalog-id"], values["--catalog-version"], values["--catalog-digest"],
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
    )


def _recover(values: dict[str, str]) -> int:
    root = Path(values["--private-root"])
    try:
        metadata = root.stat(follow_symlinks=False)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or stat.S_IMODE(metadata.st_mode) != 0o700
            or metadata.st_uid != os.geteuid()
        ):
            raise ValueError
        # Task 6 never interprets or mutates a prior artifact. Task 7 owns the
        # journal state machine; this bounded inspection only reports that fact.
        with os.scandir(root) as entries:
            for index, _entry in enumerate(entries):
                if index >= 256:
                    raise ValueError
    except (OSError, ValueError):
        print(_ERROR, file=sys.stderr)
        return 2
    _json({"project": values["--project"], "result": "recovery-unsupported-pending-task7"})
    return 2


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] not in {"prepare", "publish", "recover", "status"}:
        print(_ERROR, file=sys.stderr)
        return 2
    command, remaining = arguments[0], arguments[1:]
    plan = None
    try:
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
        option_names = set(remaining[::2])
        values = _parse(
            remaining,
            _PREPARE | _CATALOG_TUPLE if option_names & _CATALOG_TUPLE else _PREPARE,
        )
        publication = Publication()
        plan = publication.prepare(_request(values))
        if command == "prepare":
            evidence = {
                "desired_configuration_sha256": plan.desired_configuration_sha256,
                "project": plan.project_name,
                "result": "prepared",
            }
            plan.cleanup()
            plan = None
            _json(evidence)
            return 0
        result = publication.publish(plan)
        plan = None
        _json({
            "commit": result.commit,
            "parent": result.parent_commit,
            "project": result.project_name,
            "result": "published",
            "state": result.state,
        })
        return 0
    except PublicationRecoveryRequired:
        print(_ERROR, file=sys.stderr)
        return 2
    except (KeyboardInterrupt, Exception):
        if plan is not None:
            try:
                plan.cleanup()
            except BaseException:
                pass
        print(_ERROR, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
