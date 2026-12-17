# Issue #391: approved scope reset

Status: user-approved authority for the keep/simplify/park assessment. Implementation mapping pending inspection; this is not a claim of completed implementation.

This document supersedes conflicting threat-model, inventory-attestation and prerequisite requirements in the earlier #391 implementation plan and runtime-field matrix. Existing code, commits, tests and uncommitted edits remain preserved. No deletion or wholesale rollback is authorized by this reset.

## Trust and purpose

Provide shared application installation orchestration for terminal and administrator UI clients, not a hostile-host verification framework.

Trust the local administrator/backend, checked-in catalog, installed Docker/Compose tools and local deployment environment. Treat browser/request input as untrusted: use closed serializable inputs, allowed catalog bindings/options and server-side secrets. Detect ordinary configuration errors, stale approval, target conflicts and interrupted mutations. Do not treat arbitrary in-process Python or malicious root as an adversary this interface must contain.

## Required contract

- Shared read-only preflight/plan, execution of an explicitly approved stage, and status.
- Exact designated host and catalog revision; exactly declared bindings and allowed non-secret options.
- Canonical storage paths without symlinks; required existence/type, owner/mode and catalog-declared mount requirements. No writes during preflight apart from private disposable validation scratch.
- Docker/Compose prerequisites, required external network and target-project conflicts. Inspect the target application's relevant runtime state, not every unrelated container or all possible Docker fields.
- Relevant clean Git/custody state using existing production mechanisms. Unsupported cases refuse; no custom index compatibility requirement.
- Deterministic plan containing selected paths, pinned images, file/Git effects, routes/application URL, backup limitations, Homarr destination and Arcane project/admin descriptor. Secrets and credential paths/values stay out.
- Exact digest-bound approval. Preserve separate publication and deployment approvals.
- One installation lock and revalidation of relevant catalog/Git/storage/target facts before mutation; changes require a new plan.
- Reuse existing Publication custody/recovery and application-specific installer, health and duplicate-safe Homarr receipt behavior. No duplicate transaction or Compose representation.
- Results distinguish published, complete, refused and recovery_required. Complete requires actual health and matching Homarr navigation read-back. Ambiguous writes stop rather than replay.
- Generic orchestration demonstrated with Audiobookshelf end-to-end and one small future-entry fixture.

## Not acceptance requirements

- Exhaustive Docker configuration equivalence, unrelated-container validation or arbitrary daemon report attestation.
- Custom Git index parsing, sealing or compatibility machinery.
- Python-object tamper resistance, factory-only opaque objects or protection against object/base-class construction attacks inside a trusted process.
- New generic transaction engine, daemon, privilege framework, plugin system or automatic repair/rollback.
- Arcane mutation or a new project deep-link contract.

## Assessment rules

Keep working code that directly earns its place in the contract. Simplify or bypass oversized mechanisms; do not rewrite low-risk code merely for style. Park superseded machinery and review work without deleting it. Review findings must map to this authority, not reintroduce the old threat model.

No live household deployment, broad cleanup, host reboot, production media/secret use or destructive data action is authorized. Preserve the unrelated issue-373 plan in the primary checkout.

## Delivery direction

The next implementation milestones must produce usable behavior: (1) real read-only application plan, (2) approved publication/deployment/status through existing application path, (3) isolated end-to-end failure/recovery/health/Homarr qualification and PR gates. Do not add another chain of abstract observer prerequisites without demonstrating why a required end-to-end operation cannot use an existing seam.
