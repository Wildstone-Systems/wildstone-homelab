# Issue #391: reusable catalog installation contract

Status: implementation design for issue #391. This document extends, but does not replace, `catalog/README.md` and `docs/design/compose-first-product-and-installer-contract.md`.

## Scope

Provide one versioned installation module used by terminal and web clients. It plans and advances a catalog installation without adding a daemon, per-application systemd unit, second Compose model, generic transaction engine, or web-tier Docker/Git implementation.

The first adapter is Audiobookshelf. A future-entry fixture proves that the request, policy derivation, preflight, and plan are generic.

## Public seam

`catalog/installation.py` exposes one module with these operations:

- `plan(request_bytes, dependencies) -> InstallPlanV1`
- `advance(approval_bytes, dependencies) -> InstallResultV1`

Both clients submit the same canonical versioned DTOs. `plan` is read-only. `advance` is the only mutating installation operation; its closed `stage` is `publish` or `deploy`, so both stages use one backend seam while preserving the accepted rule that deployment is separately approved only after exact publication commit and `managed` classification read-back.

The closed result outcomes are `published`, `complete`, `refused`, and `recovery_required`. Only `complete` means exact managed commit read-back, healthy runtime, complete matching Homarr receipt, application URL, and Arcane handoff.

## Request and reviewed binding authority

`catalog/schemas/install-request-v1.schema.json` and the runtime parser accept only:

- schema version and request ID;
- exact catalog ID/version/digest, project name, service ID, and canonical designated host ID;
- one selection for every catalog-declared binding ID, containing only its canonical absolute host path;
- reviewed non-secret options: application origin, time zone, Homarr origin, and selected board name.

The request cannot supply owner, group, mode, mountpoint policy, mount source, filesystem, read/write access, `create_host_path`, minimum free space, or credentials. Those constraints come only from reviewed catalog metadata.

Version the project metadata to declare a closed installation policy for every bind. Rendering substitutes only selected source paths into both `compose.yaml`/the normalized model and metadata, then performs the existing full-model equality and catalog publication validation. The request must contain exactly the declared binding IDs; aliases, duplicates, overlapping paths, unsupported options, raw credentials, and credential paths fail closed.

Audiobookshelf declares four application-owned roots (`config`, `metadata`, `audiobooks`, `podcasts`) that may be absent at read-only planning time and, after deployment approval, may be created exactly once as UID/GID 1000 and mode 0750. The two external archives must already exist, be read-only application inputs, be exact mountpoints with reviewed source/filesystem policy, and are never created. Every rendered bind retains `create_host_path: false`.

## Preflight and evidence

Extract the bounded no-follow storage observation primitives from `bootstrap/preflight.py` into a shared new-architecture module; bootstrap and catalog consume the same implementation. Do not invoke the whole bootstrap policy from catalog.

For every binding, planning records canonical path spelling, component identities, final descriptor identity, type, ownership, mode, access policy, mountpoint status, mount ID/source/filesystem/options, and bounded free-space evidence where declared. Symlinks, aliases, wrong type/owner/mode/access, missing required paths, ordinary directories where mountpoints are required, wrong source/filesystem, or incomplete evidence refuse.

Application-owned paths allowed to be absent are represented by retained evidence for their exact existing parent and missing child name. `advance(stage=deploy)` reacquires the catalog lock, recomputes the canonical plan from authoritative catalog/Git/host observations, requires the exact approved digest, and revalidates every mutable identity immediately before the first directory, config, Docker, or Homarr mutation. Changed evidence refuses before application containers or networks are created.

Planning does not create application directories or files, Git state, containers, networks, or Homarr records. Private disposable validation scratch is allowed; it is not deployment-repository or application state.

### Implemented prerequisite slice 4b.1: trusted read transport

`catalog.runtime_transport` supplies a backend-only, single-use `RuntimeTransport`
context. Its exact `BackendConfig` contains installed trusted Docker and standalone
Compose executable paths, a canonical local Unix socket endpoint, and an existing
trusted scratch root. These are backend composition settings, never installation
request fields. Remote/TLS/SSH endpoints and Docker contexts are unsupported here.
The backend must protect executable installations and the scratch root from
untrusted writers; configuring a pathname is not executable attestation.

The closed read grammar provides Docker version/info, all-state container listing,
container inspection by full immutable ID, image inspection by immutable reference
or SHA-256 ID, and network listing/inspection by full ID. Compose exposes only
version and the renderer's internal config bridge. There is no public arbitrary
argv, shell, environment, executable callback, pull, install, or mutation operation.

Each context creates a private mode-0700 Docker configuration/home with an empty
mode-0600 auth configuration, no context or credential helpers, a fixed environment,
and the explicit backend endpoint. Compose runs directly from its configured
executable rather than ambient plugin discovery. Both output streams consume the
same finite cumulative ceiling; any stderr or nonzero exit produces a fixed
redacted refusal. The inherited publication process supervisor retires the owned
process group before reaping, including on timeout, output overflow, interruption,
and successful leaders with detached descendants. Reduce-only immutable ceilings
are copied into a privately issued deadline and counters. Render inventory work
and nested subprocesses consume that same session budget.

`render_catalog_project(..., runtime_transport=transport)` preserves the existing
default renderer for callers without this dependency. With it, the inherited
no-follow inventory, YAML/source and bind validators still run, Compose must report
pinned version 2.40.3 (packaging suffix permitted), and the entire canonical model
must equal the reviewed artifact. Source/model digests are recomputed; no
constructible `RenderedProject` is treated as evidence. Scratch source content,
namespace and metadata are checked across config execution with the existing tree
snapshot validator, followed by a final inventory comparison. Explicit
contradictory bind-creation evidence refuses rather than being silently replaced.

Qualification: `python3 -B -m unittest catalog.tests.test_runtime_transport -v`
uses explicitly trusted executable fixtures that run through production process
supervision. These are not live daemon observations. The new transport has also
rendered both the generic fixture and Audiobookshelf with installed real Compose
2.40.3 and a deliberately nonexistent socket endpoint: version/config only,
no daemon interaction.

Deferred to 4b.2: daemon capability/platform/host validation, complete runtime
report parsing, container/image/network/port conflict classification, opaque
runtime snapshots and revalidation. Raw transport stdout is backend parser input,
not a plan/result/browser payload and not evidence that any runtime is managed.
Planning, approvals, execution, CLI integration and Homarr changes remain deferred.

## Canonical plan and approvals

`catalog/schemas/install-plan-v1.schema.json` and runtime parsing define canonical UTF-8 JSON with sorted keys and no timestamps. The digest is SHA-256 over the canonical plan bytes with the digest field omitted.

The plan contains:

- exact request digest and catalog/project provenance;
- rendered inventory digest, desired-configuration digest, immutable image digests, routes, and files;
- designated host and each binding's reviewed policy plus observed evidence;
- expected Git parent, changed path, publication action, backup coverage/limitations, and recovery state;
- health checks, Homarr intent, application URL, and Arcane handoff descriptor;
- the stage being approved.

Publication approval binds the exact publication-stage plan. After `Publication.publish()` returns and status independently reads back the exact commit and `managed` classification, `advance` returns `published`. A fresh deployment-stage plan incorporates that commit/classification and current host/runtime evidence. A separate exact-digest deployment approval is then required. A preapproval made before publication cannot authorize deployment.

## Publication, deployment, and adapters

Publication delegates to `catalog.publication.Publication`; no Git, filesystem publication, journal, or custody behavior is reimplemented. Existing publication ambiguity remains owned by `Publication.recover()` and returns `recovery_required` until classified.

An internal closed adapter registry maps reviewed catalog IDs to application operations. The generic module derives policy and plans; adapters contain only application-specific preparation, Compose invocation, health read-back, and Homarr document details.

Refactor `catalog/bundled/projects/audiobookshelf/install.py` so both direct break-glass CLI and the shared operation call the same application functions. Shared deployment:

1. holds the bounded catalog installation lock;
2. revalidates the deployment plan and binding evidence;
3. creates only declared missing application-owned leaves with exact owner/mode;
4. writes/read-backs the non-secret installer configuration under `config`;
5. requires the reviewed `wildstone-routing` network to preexist (the shared operation never creates a network);
6. renders Compose from the canonical published project, then runs `up --wait`;
7. reads back exact container image, project/service labels, six bind sources/targets/access modes, and health;
8. completes/reuses the duplicate-safe Homarr REST receipt;
9. reads back health and receipt again before returning `complete`.

Direct Compose remains a weaker documented break-glass path and makes no installer-preflight claim.

## Credentials and browser boundary

No credential reference, file path, API key, password, backup key, or raw secret enters request, plan, result, logs, browser storage, or URLs. The privileged backend receives a fixed Homarr credential provider dependency configured outside the DTO. It opens the configured private key file with the existing no-follow/mode/bounded-read rules only when the deployment stage reaches Homarr. Tests inject an in-memory provider that returns secret-shaped bytes at runtime; no secret-shaped fixture is committed.

The future Catalog UI receives only the closed DTO/result. Its container has no Docker socket, Git credentials, Homarr key, private key, or host filesystem authority.

## Arcane handoff

Origin/main has no stable per-project Arcane deep-link contract. V1 therefore returns a versioned descriptor only: designated host ID, canonical project name/path, and the reviewed Arcane administration origin. It does not claim a project deep link or mutate Arcane. Ongoing runtime operations belong to Arcane; SSH/direct Compose remains break glass.

## Concurrency and partial outcomes

One same-process mutex plus the existing root-owned `/run/lock/wildstone-catalog.lock` serializes planning observations that lead to approval and each `advance` call. Contention refuses predictably with no mutation.

Publication ambiguity delegates to the publication journal and recovery. After managed publication:

- exact absent runtime may be deployed after fresh approval;
- exact matching healthy runtime resumes at Homarr verification;
- exact matching unhealthy or stopped runtime is refused for explicit operator review;
- duplicate, foreign, mixed, transitioning, or configuration-drifted runtime is `recovery_required` and is never overwritten;
- unknown Compose mutation outcome is read back once; exact matching healthy state may continue, otherwise it is `recovery_required`;
- Homarr `prepared` receipt remains `recovery_required`; `complete` is an idempotent exact no-op.

No uncertain write is replayed.

## Files

- Add `catalog/installation.py`.
- Add `catalog/schemas/install-request-v1.schema.json` and `install-plan-v1.schema.json`.
- Add shared bounded storage-observation module and update `bootstrap/preflight.py` to consume it.
- Version catalog project metadata/render bindings for closed path selections.
- Refactor the Audiobookshelf installer behind the internal adapter while preserving its direct CLI.
- Add `catalog/tests/test_installation.py`, schema fixtures/sabotage tests, a future-entry fixture, and isolated real qualification.
- Update catalog/operator documentation without changing live household state.

## Acceptance evidence

Unit and contract tests must prove closed schemas, deterministic digests, terminal/UI-equivalent canonical bytes, wrong owner/mode, missing required paths, ordinary-directory mount refusal, wrong source/filesystem/access, symlink/component replacement, stale evidence, lock contention, hostile DTOs, redaction, publication read-back, runtime classification, Homarr receipt idempotency, and recovery-required outcomes.

The isolated real Audiobookshelf qualification must prove a failed preflight leaves zero application containers and networks, and that success uses the canonical published project, reaches health, completes the exact Homarr app/link, reports commit/classification, and returns the Arcane descriptor. No live household deployment is authorized.
