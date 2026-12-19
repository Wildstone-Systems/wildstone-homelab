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

### Implemented slice 4b.2: bounded read-only runtime observation

`catalog.runtime_observation.inspect(request, catalog_root=..., backend=...,
local_host=...)` accepts the exact issued `InstallRequestV1`, a trusted canonical
bundled-catalog root, the approved transport's exact backend configuration and
trusted `LocalHost` enrollment facts (designated host, daemon ID/name, platform).
The request's catalog tuple selects the **project entry's** ID/version/inventory
digest, as in publication provenance; it is not the catalog container's ID/version.
No constructible rendered project, candidate model, source loader, command
callback, endpoint or environment is accepted from a request.

The observer retains the complete catalog tree, resolves checked-in provenance,
and renders selected bindings through the inherited full-model validators and
production transport. It retains/rechecks source namespace/content/metadata
throughout the reads, renders again, and finishes with source and canonical-path
identity revalidation. Source mutation-and-restoration is stale evidence too.
One internally issued transport budget covers source qualification, all reads,
parsing/work and final checks: at most 32 subprocesses, 30 seconds and 16 MiB
combined subprocess output by default; callers may only reduce these ceilings.
Each complete report is at most 1 MiB, depth 32, collections/fleet at most 256.

Support is capability-based: Linux/amd64, enrolled local daemon identity,
stable Docker Engine >=26.0.0 (the existing bootstrap floor), an effective API
>=1.45 with coherent daemon/client advertised ranges, standalone Compose 2.40.3,
reviewed external local bridge networks, bind mounts and the closed Compose
service option set implemented by the observer. API1.45 is required for exact
requested-alias inspection semantics, not because a synthetic fixture happened
to report a particular Docker28/API1.51/minimum1.24 tuple. Required fields and
API availability, known family ceilings, generated Compose aliases/Docker DNS
names, full restart-policy matching, operational shape tables, stable evidence
and explicit volatile exclusions are enumerated in
[`2026-12-16-issue-391-runtime-field-matrix.md`](2026-12-16-issue-391-runtime-field-matrix.md),
with official Docker API/specification and pinned Compose/Moby source citations.
That matrix was established before the review-fix implementation. It is the
whole-field review checklist; no operational field may be silently decorative.
Missing network/image, different
platform/host/capability, unknown report extensions or unsupported model options
refuse; there is no pull, repair, network creation or runtime mutation. Known Docker API
decorative fields are explicitly allowlisted, bounded/parsed and discarded;
required identity, labels, mount, network, state/health, digest and port fields
have semantic shape checks. New Docker fields need a deliberate parser review.
Full all-state listing and full-ID inspection include stopped and transitioning
containers and unrelated containers that could reserve reviewed host ports.
Malformed/duplicate/contradictory reports cannot be hidden by target selection.
Immutable image reference-to-local-ID association is read without a pull.
Effective container image/config, exact project/service identity, bind
source/target/access and no-create policy, required networks/attachment identities,
health and declared published ports are checked. External bind `read_only` means
container access, not a requirement that its host filesystem be mounted read-only.

The closed outcomes are:

- `absent`: no target or ambiguous names, no relevant published-port conflict,
  and observed prerequisites are available;
- `healthy`: the complete exact supported target is running with its required
  healthy healthchecks (or running when the reviewed service has none);
- `unhealthy`: exact configuration exists but is stopped or unhealthy;
- `conflict`: foreign/ambiguous/duplicate/mixed/transitioning or configuration-drifted
  target, or a possible reviewed host-port conflict;
- `refused`: incomplete, malformed, unavailable, unsupported, over-budget or
  changed evidence. `reason` is fixed `unavailable_or_invalid`, or `stale` from
  explicit snapshot revalidation; no daemon stderr or private values are exposed.

None means installation permission. `RuntimeSnapshot` is immutable, opaque,
process-local, nonserializable and exposes only outcome/reason. It retains bounded
relevant identity/config evidence, not fleet reports, env, health logs or secrets.
Configuration equality uses process-keyed fingerprints, not exportable raw config
or dictionary-testable hashes of environment values. `revalidate(snapshot, ... )`
performs a fresh bounded observation and rejects changed/request/source evidence.
Three fixed inventory passes surround the final render, with source checks
between phases. This is **bounded point-in-time evidence**, not an atomic daemon
snapshot, writer fence, guarantee against change-and-restoration between reads,
or a promise about anything after return. A future writer still needs its own
approved fencing and immediate revalidation.

Qualification: `python3 -B -m unittest catalog.tests.test_runtime_observation -v`
executes explicitly trusted synthetic Docker/Compose fixtures through the actual
production transport/supervisor. The future-reader catalog fixture is synthetic
and generated from checked-in source under disposable test authority, not a newly
qualified image or production catalog entry. One test uses installed real Compose
2.40.3 for both config renders/version with a deliberately nonexistent endpoint,
while Docker inventory still comes from the explicitly trusted synthetic
executable. No live daemon, household runtime, pull or lifecycle qualification is
claimed. Plans, approvals, mutations, CLI integration, Arcane and Homarr remain
deferred.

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
