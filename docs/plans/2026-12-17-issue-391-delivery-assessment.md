# #391 delivery assessment after scope reset

Authority: `2026-12-17-issue-391-scope-reset.md` supersedes conflicting earlier plans and field matrices. Assessment inspected HEAD 141989397476fa5fdcafc69982723f3973192150 and preserved uncommitted runtime edits. No earlier work is deleted or reset.

## Keep / simplify / park

KEEP:
- Closed request JSON parsing, canonical request bytes and digest in installation.py. Existing object wrappers may stay, but are not a security acceptance requirement.
- V3 reviewed binding policy, v1/v2 compatibility, selected-source/timezone rendering and full real-Compose model comparison.
- Existing Publication.prepare/publish/recover, journal, custody/read-back, candidate-derived binding/policy checks.
- Storage inspect/revalidate, trusted bounded runtime transport, application installer persistence/health/Homarr receipts.
- Arcane/Compose guard compatibility changes used by existing callers. No new Arcane feature.

SIMPLIFY in the new executable path:
- Target-only Git state using existing production Git/custody helpers; no new binary-index machinery. Disclose inherited publisher cleanliness restrictions.
- Target-project all-state containers, required network existence, Docker/Compose prerequisites. No unrelated-fleet equivalence. An absent local pinned image may be pulled during separately approved deployment; it is not itself a read-only planning failure.
- Relevant storage freshness: final targets/permissions/mounts and stable ancestor identity, not unrelated ancestor ctime or whole-host mount activity.
- Small explicit installer lock ownership seam so the existing publisher can use caller-held authority without reacquisition. Never retain locks/live publication plans across human approval.

PARK, preserve, do not call from the new installer:
- git_observation.observe_project and custom index parser/sealed-copy lifecycle.
- Exhaustive runtime_observation.inspect/revalidate, full-fleet field matrices and their pending edits.
- Further Python-object forgery/tamperproofing work and exhaustive compatibility qualification.

Existing low-risk working code is not rewritten merely for aesthetics. Parked code/tests remain preserved; they do not create new acceptance promises for this delivery.

## Three usable milestones

1. **Plan, approved publication, published status.** Shared backend + terminal entry points: deterministic stage-bound plan/digest, target prerequisites, recheck under one lock, existing publisher execution, exact committed/published read-back. No deployment or Homarr mutation.
2. **Fresh deployment approval, ABS completion and status.** New deployment plan bound to published commit; minimal ABS adapter refactor for explicit scattered roots and canonical published Compose; required network preexists; durable nonsecret env; health and supported Homarr app/item read-back; honest interruption/ambiguous outcomes without replay/repair.
3. **Generic reuse and isolated end-to-end qualification.** One tiny independent fixture entry/adapter through the same public seam, fresh-process status, concurrency/interruption checks, isolated real ABS flow, review and current-head PR gates.

No additional observer prerequisite series without demonstrating why an actual milestone cannot use existing seams.

## Concrete integration obligations

- Generic orchestration contains no ABS application logic; checked-in adapter selection only, never browser import/executable paths.
- ABS currently assumes app_root and bundled PROJECT_ROOT; adapt explicit config/metadata/audiobooks/podcasts roots and archives, and pass published project path into command/health helpers. CLI may remain a translating wrapper.
- Keep durable config/receipt compatibility: exact compatible legacy state or refuse, never overwrite/reinterpret silently.
- Validate application_origin against the declared route: current rendering does not configure arbitrary origins.
- Ensure accepted paths/options are representable in durable dotenv, or refuse before publication rather than failing later.
- Homarr complete requires app plus exact selected-board item read-back, not receipt presence alone. Ambiguous writes stop; no duplicate replay.
- Installer status/receipt must not occupy the publisher transaction session namespace whose existing invariants require exactly one session.

## Acceptance focused on delivery

Closed serializable browser inputs and server-side secrets; deterministic full stage plan; relevant stale facts refused before mutation; separate publish/deploy approvals; one writer lock; preflight creates no app roots/containers/networks/Homarr objects; canonical published project actually used; explicit roots and missing leaves handled; wrong owner/mode/symlinks/mounts refuse; health and duplicate-safe Homarr completion; exact Git/custody status; honest recovery_required on uncertain writes; no destructive automatic remediation; ABS actual flow plus small independent fixture.

Run affected owning regression suites in completed bounded batches and architecture/Compose/diff checks. Use tests for delivered promises, not more exhaustive attestation. Real daemon qualification must be isolated, explicitly separate from synthetic fixture reports. No live household deployment, production media/secrets, broad cleanup or host reboot.

## Preservation

Continue existing branch initially; leave parked work uncalled. Preserve four dirty runtime/matrix files and both new reset/assessment documents. If PR scope later needs extraction, use a separate clean worktree and select kept changes; leave this branch and dirty bytes untouched. No stash/reset/clean/delete authorized.
