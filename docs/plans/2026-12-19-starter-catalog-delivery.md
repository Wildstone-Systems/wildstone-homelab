# Starter catalog and comparison-row UI implementation plan

> **For Hermes:** Use subagent-driven-development for implementation and specification-first, quality-second review.

**Goal:** Deliver a runnable administrator catalog with comparison-row layout B and a real approved application-install path, then open a PR for owner testing.

**Architecture:** Continue the committed #391 shared plan/execute/status backend; use one reviewed Compose representation and existing publication custody. A small independent Catalog UI is a thin client, not a revival of legacy Keystone. Six starter candidates are Immich, Audiobookshelf, Jellyfin, Seerr, Home Assistant Container and Navidrome; Hermes Agent is deferred. Displaying a candidate never asserts it is installable or qualified.

**Tech stack:** Existing Python catalog backend; dependency-light browser UI and local administrator transport chosen after inspecting repository guidance. Use approved scratch prototype only as visual inspiration.

## Superseding product authority

The user approved minimal app installation: reviewed image/version pins, required runtime dependencies, app-owned persistence, expected first-run readiness, URL/backup inventory/manual setup handoff, safe reruns. No OIDC, initial user provisioning, libraries, cross-app integrations or Homarr dashboard/tile is a prerequisite or completion gate. Initial setup wizards are valid first-run states. Required service startup credentials remain private backend concerns.

Preserve existing Homarr receipt semantics and historical behavior; add an explicit basic path with no Homarr inputs, credential reads or calls rather than silently accepting historical complete receipts as basic evidence. Separate publication and deployment approvals, stale-plan refusal, one installation lock, exact configuration authority, private safe first-run exposure and honest recovery_required remain mandatory. No automatic repair, deletion, rollback, update or uninstall.

Trust administrator/backend, checked-in catalog and installed tools. Validate browser/request input. Do not expand into hostile-root verification, exhaustive fleet observation, custom Git-index parsing or Python-object attestation.

## Workspace and preservation

Dedicated implementation worktree, branch `agent/starter-catalog`, starts with committed #391 HEAD 04ce879b1e2b1ed15b3259c06d797f0caf6b7048 merged with current main ceb07ad049a372a9d3e1bfd8fe418422cfd93353 (includes #394). Original #391 worktree and four parked dirty files remain untouched. No destructive Git, shared Docker mutations, household deployment, production credentials/media or host reboot. No production deadlines widened to manufacture qualification.

Read CONTRIBUTING.md, docs/architecture/README.md, ADR-W052, current product contract, #391 scope-reset/delivery-assessment, catalog/INSTALLATION.md and relevant code before editing. This document supersedes older Homarr-required basic-install promises only.

## Sequential delivery slices

1. **Homarr-free basic backend:** Reproducer first; explicit basic inputs and public interface semantics, planning, execution, fresh status and duplicate behavior through the existing ABS adapter; no Homarr credentials or read or write requests. Preserve legacy behavior and receipts. Own backend/parser/adapter tests, minimal docs. Do not build a new transaction engine.
2. **Comparison-row catalog surface:** Independent `catalog/web/` assets; authoritative candidate metadata; actual read-only catalog/installed/qualification data transport. Pending entries disabled with concrete reason, not simulated success. Search/categories, prerequisite rows and accessible detail/config/review drawer. No calls to old console APIs, browser secrets or Docker socket. Implement in disjoint files while slice 1 runs; execution wiring follows slice 1.
3. **Real UI-to-backend vertical slice:** Bind trusted backend configuration outside browser, enforce administrator-only local access and CSRF/origin protections proportionate to local privileged UI, closed endpoints invoking same plan/execute/status, separate human approvals, status/read-back. CLI/UI contract tests plus real browser tests. UI unknown/unavailable must not imply healthy or absent. Do not offer installation without a usable configured backend.
4. **Additional minimal entries:** Add and qualify one independently reusable entry (Navidrome preferred), then Jellyfin, Seerr, HA Container, Immich as bounded slices. Review upstream release pins and essential dependencies; no invented image digests. HA has no Supervisor/add-ons; hardware acceleration excluded from initial Jellyfin/Immich profiles. Six visible candidates can precede six qualified installers but must say so.
5. **Owner-test packaging and PR:** Document exact start/access/installer commands and what is or is not bundled by foundation installer. Run focused owning regression and architecture gates; spec review then quality review on current assembled artifact. Open a draft PR if isolated real qualification remains blocked, with explicit missing acceptance and no merge-ready claim. Parent verifies remote branch and PR head/body before reporting URL. Do not close issues or merge.

## Verification and known blocker

Use RED/GREEN tests for new behavior, safe fixture execution, actual browser exercise, canonical CLI/UI plan/approval checks and no-Homarr regressions. Never claim mocks qualify live application installation. The recorded real #391 QEMU run exhausted inherited publisher 30s elapsed allowance; no approved faster runner is currently established. Discover a safe permitted alternative or clearly disclose the blocker; do not retry software QEMU repeatedly or provision privileged Docker on shared host. A working catalog browser alone does not satisfy requested capability installation.

## Review and completion

Every accepted slice receives independent spec review then code-quality review. Fix actual in-scope findings and rerun dependent tests/reviews. No publishing unreviewed code as merge-ready. Parent owns GitHub write and verification. User requested a PR/link and intended testing tomorrow; no guarantee of readiness until execution evidence supports it.

## Current session goal: one usable Audiobookshelf path and catalog UI

The latest explicit goal narrows this session to **one genuinely usable catalog
installation path for Audiobookshelf and a catalog UI**. It supersedes adding
more entries as part of this delivery. Existing work is retained; the additional
five candidates stay visibly unavailable until separately qualified.

Completion requires:

1. A real browser can browse the comparison-row catalog, configure the declared
   Audiobookshelf bindings, inspect the exact backend plans and separately approve
   publication and deployment through the shared plan/execute/status operation.
2. The approved operation installs the pinned real Audiobookshelf project in an
   isolated permitted environment, verifies health and persistence, and hands off
   a demonstrated private native first-run endpoint. No personal accounts, OIDC,
   configured libraries or Homarr board/tile are required for basic installation.
3. Fresh status after success and safe duplicate submission remain consistent
   with observed state; interrupted or uncertain operations retain explicit
   recovery-required behavior without replay. Explain earlier intermittent
   failures rather than treating a later passing retry as a fix.
4. Wrong bindings, stale approvals, declined work and conflicts refuse before
   unintended runtime effects. Preserve old receipt meanings and existing data.
5. Resolve the current secret-scan and catalog-qualification findings, qualify
   the actual UI/backend path, obtain current-head spec then quality review and
   passing applicable CI, and deliver pinned, exercised launch/access instructions.
   Report explicitly whether distribution is standalone or foundation-integrated;
   do not claim the foundation installer ships this UI when it does not.

This session owns `agent/starter-catalog` and PR #397. The parallel session owns
`agent/minimal-installer`, PR #398 and its primary-VM continuation work. Do not
edit that worktree or change the primary VM, household services, shared storage,
or the agent host's Docker runtime. Use inspected fixture-only local tests and
an appropriately isolated hosted qualification lane for real runtime evidence;
no new VM is requested from the operator. No reset, prune, data deletion,
unrelated Git cleanup, deadline widening or new privileged deployment framework.

## Private first-run access gap

The first hosted browser qualification uses a test-only loopback relay. Even a
passing run cannot establish a usable operator handoff through that relay.
Prefer the existing foundation's operator-started SSH local-forward pattern for
basic Audiobookshelf first-run access, rather than requiring shared Caddy, DNS
or client-CA changes. This is a delivery decision, not implemented capability.

The required vertical slice is fresh read-only discovery of the exact healthy
application's network endpoint, a separately labeled private-access handoff in
the existing backend/UI, and exercised operator instructions. Keep the planned
HTTPS hostname explicitly unverified. Do not persist ephemeral container IPs in
receipts, treat host IDs as SSH login destinations, publish host ports, replay
installation when access discovery fails, or configure a host SSH service.

Qualification must exercise the documented real SSH forward in the disposable
hosted lane, not relabel the test relay. Verify loopback-only client binding,
native first-run access without account initialization, port-conflict handling,
endpoint rediscovery after recreation and exact owned cleanup. Preserve the
current committed CI experiment while it finishes; do not supersede its head
merely to combine this still-unimplemented follow-up.

The first hosted attempt finished with catalog unit failures before the live
browser step. Keep that full required qualification unchanged. Add a separate,
explicitly opted-in manual development experiment on a disposable GitHub-hosted
runner so the real browser/SSH/application path can be exercised without first
requiring the whole legacy-compatible suite to pass. Its result is experiment
evidence, never release clearance; required PR checks remain unconditional and
must pass before delivery. Retain scan-gated closed diagnostics on failure.

SSH-fixture scope correction: require successful native SSH authentication before
application, Docker, mount, network or publication effects, not before every
owned fixture scratch write. Do not implement a second account/password policy
or read shadow hashes. The temporary key-only listener uses existing Ubuntu PAM
account policy without editing PAM files, unlocking users, or configuring the
host SSH service. Native account denial remains a failed experiment before
application effects; client/host-key trust and loopback restrictions remain.

After the first complete isolated pass, close recreation/rediscovery coverage
using a separate explicit test-only opt-in for the already-owned fixture.
Preserve application storage, Git and receipts; verify changed container identity,
fresh endpoint read-back, native first-run access and idempotent status afterward.
Do not require the IP address to change, silently reuse installation approval,
add production runtime controls, initialize accounts, or act on household hosts.
Per-client connection status remains unverified even when the software handoff
has passed isolated qualification; UI and documentation must distinguish these.

Storage-observation correction: ordinary namespace activity in mutable storage
roots or shared ancestors is not path replacement. Directory identity binds
stable device/inode/type/mode/UID/GID, not content-induced directory ctime.
Retain no-follow traversal and retained-path revalidation, exact mount/source/
filesystem/access checks, capacity thresholds, budgets and all wrong-owner/mode
refusals. Immutable catalog, configuration, Git and receipt file checks keep their
existing content/ctime protections. This supersedes the storage-directory ctime
stability wording only; it adds no hostile-root or transient-change attestation.
Keep public operation-plan identity fields and legacy receipt meaning compatible.

## Qualification checkpoint (2026-12-21)

The earlier “not implemented” access-gap wording above describes the historical
starting point, not the current implementation. At commit
`eff3c064da110d3dd85e47a9b895d013cea4d919`, the isolated development job in
[run 50745779997](https://github.com/Wildstone-Systems/wildstone-homelab/actions/runs/50745779997)
produced a passing closed report: real browser publication and separately
approved deployment, pinned healthy Audiobookshelf with six mounts, documented
loopback SSH access to native first-run (`isInit: false`), fresh status after a
browser restart, safe duplicate submission, unchanged durable files and one
Compose up, followed by successful owned cleanup. This is development-job
proof, not a claim that the entire workflow or release gates passed.

The original intermittent status event remains untraced. A separate controlled
filesystem reproduction demonstrated ordinary directory-ctime churn causing
false recovery; the narrow correction passes the parent-reproduced 31 owning
tests, including fresh API/CLI status and duplicates during namespace activity.
Independent storage review and current-head hosted qualification remain required.
The recreation slice has scoped review clearance after modeling only Compose
2.40.3's exact generated replacement-label addition; actual opted-in recreation
and endpoint rediscovery remain unexercised. Actual future-client connectivity,
planned HTTPS, full applicable CI and assembled-product review remain separate
completion gates. Nothing here authorizes household deployment or foundation
integration.
