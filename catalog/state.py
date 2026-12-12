import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from catalog.schema import ValidationError, validate_project_name


_VERSION_PATTERN = re.compile(r"[1-9][0-9]{0,9}")
_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")


class StateResult(str, Enum):
    INVALID = "invalid"
    PENDING = "pending"
    DIRTY = "dirty"
    MANAGED = "managed"
    MODIFIED = "modified"
    CUSTOM = "custom"


@dataclass(frozen=True)
class CatalogProvenance:
    project_id: str
    version: str
    digest: str


@dataclass(frozen=True)
class StateInput:
    """Evidence supplied to the pure fail-closed state classifier."""

    head_present: bool
    head_valid: bool
    candidate_differs: bool
    catalog_provenance: Optional[CatalogProvenance]
    catalog_resolves: bool
    metadata_digest: Optional[str]
    head_digest: Optional[str]
    catalog_desired_digest: Optional[str]
    input_valid: bool = True


def _exact_bool(value: object) -> bool:
    return type(value) is bool


def _valid_digest(value: object) -> bool:
    return type(value) is str and _DIGEST_PATTERN.fullmatch(value) is not None


def _valid_provenance_values(
    project_id: object, version: object, digest: object,
) -> bool:
    try:
        validate_project_name(project_id)
    except ValidationError:
        return False
    return (
        type(version) is str
        and _VERSION_PATTERN.fullmatch(version) is not None
        and _valid_digest(digest)
    )


def _snapshot_read(value: object, field: str, _boundary: str) -> object:
    """Read one exact DTO field; the boundary is a deterministic test seam."""

    return object.__getattribute__(value, field)


def classify_state(evidence: StateInput) -> StateResult:
    """Classify one immutable snapshot without rereading caller-owned DTOs."""

    if type(evidence) is not StateInput:
        return StateResult.INVALID

    head_present = _snapshot_read(evidence, "head_present", "outer.head_present")
    head_valid = _snapshot_read(evidence, "head_valid", "outer.head_valid")
    candidate_differs = _snapshot_read(
        evidence, "candidate_differs", "outer.candidate_differs",
    )
    provenance = _snapshot_read(
        evidence, "catalog_provenance", "outer.catalog_provenance",
    )
    catalog_resolves = _snapshot_read(
        evidence, "catalog_resolves", "outer.catalog_resolves",
    )
    metadata_digest = _snapshot_read(
        evidence, "metadata_digest", "outer.metadata_digest",
    )
    head_digest = _snapshot_read(evidence, "head_digest", "outer.head_digest")
    catalog_desired_digest = _snapshot_read(
        evidence, "catalog_desired_digest", "outer.catalog_desired_digest",
    )
    input_valid = _snapshot_read(evidence, "input_valid", "outer.input_valid")

    provenance_present = provenance is not None
    provenance_project_id = provenance_version = provenance_digest = None
    if provenance_present:
        if type(provenance) is not CatalogProvenance:
            return StateResult.INVALID
        provenance_project_id = _snapshot_read(
            provenance, "project_id", "provenance.project_id",
        )
        provenance_version = _snapshot_read(
            provenance, "version", "provenance.version",
        )
        provenance_digest = _snapshot_read(
            provenance, "digest", "provenance.digest",
        )

    booleans = (
        head_present, head_valid, candidate_differs, catalog_resolves, input_valid,
    )
    if not all(_exact_bool(value) for value in booleans):
        return StateResult.INVALID
    if provenance_present and not _valid_provenance_values(
        provenance_project_id, provenance_version, provenance_digest,
    ):
        return StateResult.INVALID
    digests = (metadata_digest, head_digest, catalog_desired_digest)
    if any(value is not None and type(value) is not str for value in digests):
        return StateResult.INVALID
    if not input_valid:
        return StateResult.INVALID

    if not head_present:
        if (
            head_valid
            or not candidate_differs
            or metadata_digest is not None
            or head_digest is not None
        ):
            return StateResult.INVALID
        if not provenance_present:
            if catalog_resolves or catalog_desired_digest is not None:
                return StateResult.INVALID
        elif not catalog_resolves or not _valid_digest(catalog_desired_digest):
            return StateResult.INVALID
        return StateResult.PENDING

    if not head_valid:
        return StateResult.INVALID
    if not _valid_digest(metadata_digest) or not _valid_digest(head_digest):
        return StateResult.INVALID
    if metadata_digest != head_digest:
        return StateResult.INVALID

    if not provenance_present:
        if catalog_resolves or catalog_desired_digest is not None:
            return StateResult.INVALID
    elif not catalog_resolves or not _valid_digest(catalog_desired_digest):
        return StateResult.INVALID

    if candidate_differs:
        return StateResult.DIRTY
    if not provenance_present:
        return StateResult.CUSTOM
    if head_digest == catalog_desired_digest:
        return StateResult.MANAGED
    return StateResult.MODIFIED
