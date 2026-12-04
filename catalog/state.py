import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional


_ID_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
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
    return isinstance(value, str) and _DIGEST_PATTERN.fullmatch(value) is not None


def _valid_provenance(value: object) -> bool:
    return (
        isinstance(value, CatalogProvenance)
        and isinstance(value.project_id, str)
        and _ID_PATTERN.fullmatch(value.project_id) is not None
        and isinstance(value.version, str)
        and _VERSION_PATTERN.fullmatch(value.version) is not None
        and _valid_digest(value.digest)
    )


def classify_state(evidence: StateInput) -> StateResult:
    """Classify custody evidence without reading Git or the filesystem."""

    if not isinstance(evidence, StateInput):
        return StateResult.INVALID
    booleans = (
        evidence.head_present,
        evidence.head_valid,
        evidence.candidate_differs,
        evidence.catalog_resolves,
        evidence.input_valid,
    )
    if not all(_exact_bool(value) for value in booleans) or not evidence.input_valid:
        return StateResult.INVALID

    if not evidence.head_present:
        if (
            evidence.head_valid
            or not evidence.candidate_differs
            or evidence.metadata_digest is not None
            or evidence.head_digest is not None
        ):
            return StateResult.INVALID
        if evidence.catalog_provenance is None:
            if evidence.catalog_resolves or evidence.catalog_desired_digest is not None:
                return StateResult.INVALID
        elif (
            not _valid_provenance(evidence.catalog_provenance)
            or not evidence.catalog_resolves
            or not _valid_digest(evidence.catalog_desired_digest)
        ):
            return StateResult.INVALID
        return StateResult.PENDING

    if not evidence.head_valid:
        return StateResult.INVALID
    if not _valid_digest(evidence.metadata_digest) or not _valid_digest(evidence.head_digest):
        return StateResult.INVALID
    if evidence.metadata_digest != evidence.head_digest:
        return StateResult.INVALID

    if evidence.catalog_provenance is None:
        if evidence.catalog_resolves or evidence.catalog_desired_digest is not None:
            return StateResult.INVALID
    else:
        if (
            not _valid_provenance(evidence.catalog_provenance)
            or not evidence.catalog_resolves
            or not _valid_digest(evidence.catalog_desired_digest)
        ):
            return StateResult.INVALID

    if evidence.candidate_differs:
        return StateResult.DIRTY
    if evidence.catalog_provenance is None:
        return StateResult.CUSTOM
    if evidence.head_digest == evidence.catalog_desired_digest:
        return StateResult.MANAGED
    return StateResult.MODIFIED
