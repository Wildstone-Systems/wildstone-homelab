from dataclasses import dataclass
from typing import Optional, Tuple


CatalogProvenance = Tuple[str, str, str]


@dataclass(frozen=True)
class StateInput:
    """Already-validated evidence consumed by the pure state classifier."""

    head_present: bool
    head_valid: bool
    candidate_differs: bool
    catalog_provenance: Optional[CatalogProvenance]
    catalog_resolves: bool
    metadata_digest: str
    head_digest: str
    catalog_desired_digest: Optional[str]
    input_valid: bool = True


def classify_state(evidence: StateInput) -> str:
    """Classify deterministic custody state without reading Git or the filesystem."""

    if not evidence.input_valid:
        return "invalid"
    if evidence.head_present and not evidence.head_valid:
        return "invalid"
    if not evidence.head_present:
        return "pending"
    if evidence.metadata_digest != evidence.head_digest:
        return "invalid"

    if evidence.catalog_provenance is None:
        if evidence.catalog_resolves or evidence.catalog_desired_digest is not None:
            return "invalid"
    elif not evidence.catalog_resolves or evidence.catalog_desired_digest is None:
        return "invalid"

    if evidence.candidate_differs:
        return "dirty"
    if evidence.catalog_provenance is None:
        return "custom"
    if evidence.head_digest == evidence.catalog_desired_digest:
        return "managed"
    return "modified"
