# #391 milestone 3: qualification attempt — blocked, not complete

Authority: the approved scope reset and delivery assessment in this directory.
Starting branch: `agent/issue-391-catalog-install-preflight`, base
`fc6c649101ebe7c30e9233d17c812be29f017926`.

## Outcome

The independent test-only adapter completes the generic public flow. The real
isolated Audiobookshelf/Homarr flow **does not pass**. A real guest daemon,
required external archive mounts, missing-network refusal and publication plan
were exercised. Approved publication stops in the inherited publisher's bounded
Compose verification, before application/Homarr deployment. There is no real
published application commit, ABS health/six-bind evidence, Homarr app/item GET
qualification, complete status or duplicate-deployment evidence from this attempt.
Do not treat the synthetic tests or this harness as that evidence.

No push, GitHub operation, host reboot, household deployment, production media or
production credential use occurred. No mutating Docker command targeted the
shared agent daemon. The four parked dirty files remain outside this commit.

## Versioned artifacts

- `catalog/tests/real_install_qualification.py`: software-QEMU driver using the
  existing disposable VM transport, reviewed cloud/runtime pins, loopback SSH,
  no host Docker socket/filesystem passthrough, and a private ownership manifest.
- `catalog/tests/install_qualification_guest.py`: actual separate-process public
  CLI stages, real tmpfs archive mounts and disjoint owned roots, transparent
  real-Compose invocation recorder, supported Homarr onboarding/API-key setup,
  health/bind/image/app/item read-back and duplicate assertions. The unvisited
  post-publication stages remain **unqualified**, not assumed correct.
- `catalog/tests/fixtures/clock_adapter.py` and
  `catalog/tests/test_independent_deploy_fixture.py`: one-state-root controlled
  executable adapter. A fixed test-only CLI wrapper registers it; the production
  registry remains fixed to the checked-in production application. No plugin
  selector or household catalog entry is added.

Run the real attempt from the repository with a private scratch directory:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -m catalog.tests.real_install_qualification
```

The host driver returns nonzero unless the guest report says `passed`. The guest
transport returns a JSON diagnostic document even for failed qualification; that
transport success is not qualification success. Private disk/seed/source evidence
is retained with exact ownership, rather than broadly removed. Failed attempts
must not replay their publication/deployment approvals.

## Actual isolation and blocker

The checksum-verified cloud image was
`104057a8e744fa36b713544e6b8e73dc7af2ecbfd4fc24914b518b708906041d`.
The guest observed Docker `29.1.3`, API `1.52`, Compose
`2.40.3+ds1-0ubuntu1~24.04.1`, and PyYAML `6.0.3`. Git and the hash-locked Python
renderer dependency were installed in the guest only. Initial missing-PyYAML
refusal was corrected in fixture provisioning, not bypassed in production.

Only the default shared Docker context exists; no preexisting isolated native
endpoint was found. There is no rootless socket or `/dev/kvm`; `unshare -Ur true`
failed writing `uid_map` with `Operation not permitted`; noninteractive sudo was
unavailable. Software QEMU successfully provided root and a separate daemon.
A privileged Docker-in-Docker fixture on the shared agent daemon was **not**
created as an unreviewed fallback.

The real publication plan selected catalog v3 digest
`7851190b3f7bf5e6f6c08915cea46eeed121f925f4f3687bdc225c21ac2f1c2d`.
The last attempted plan digest was
`1394dd15c150182b3bd643869b52a7dae7a0bfd27fb9deb1c342c62aff7d4240`,
bound to scratch repository parent
`5479c8c51682f3dce8c1a2aa928ab28d149203df` and the expected admin-navigation-only
Arcane descriptor. Missing-network plan exited 2/refused; after creating only the
owned fixture network, the publication plan exited 0/planned. Approved execute
then exited 1 with a precredential traceback from
`Publication.publish -> compose_bind_guard.verify -> _run_compose_with_deadline`.
Its `failed` branch refused before namespace publication.

A read-only launcher differential in the same guest succeeded for all four cases:
direct Compose 1.034s, Docker-plugin Compose 1.826s, direct inherited-FD Compose
0.882s, and plugin inherited-FD Compose 1.880s; every exit was 0, stdout 2325
bytes and stderr empty. Thus neither an absent Compose executable nor a generally
broken FD/plugin launch explains the publisher failure. Aggregate publication
budget consumption under TCG was still a hypothesis in that initial attempt. The later
[bounded diagnosis](2026-12-17-issue-391-bounded-diagnosis.md) directly measured
30-second aggregate elapsed exhaustion: final Compose succeeded, then the next
Git reader was admitted with only 0.002582s and refused after the global deadline.
No production time, subprocess, output or model check was widened to obtain a pass.

Following that bounded diagnosis, continuation requires an explicitly approved
faster isolated runner meeting the unchanged publisher elapsed ceiling. The
full real ABS/Homarr qualification and exact pinned-image `board.getItems` GET
remain blocking acceptance criteria.

## Narrow changes with RED → GREEN

1. The generic adapter factory eagerly required a Homarr credential even for the
   independent credential-free fixture. The fixture failed before the change;
   credentials now fail closed when an application actually consumes its provider.
   ABS still consumes the provider during read-only review. The production registry
   is not expanded.
2. Final publication revalidation reused the read-only runtime session opened
   before Git/full-model preparation. Expiring that session after actual fixture
   preparation reproduced refusal. Final runtime observation now uses a fresh
   bounded reader under the same writer authority, like deployment read-back.
3. A publisher `GuardError` escaped the public backend as a traceback. Injecting
   that exact error at the existing prepublication boundary reproduced it. The
   backend now returns conservative `recovery_required`, unknown custody and no
   invented commit. It retains the existing publisher evidence/cleanup policy;
   it does not replay, repair, commit or assert unchanged state.

These tests passed after their corresponding changes. The final GuardError DTO
change was unit-qualified; it was not rerun in another real VM and is not a real
publication success. No bundled image, installer bytes or catalog digest changed.

## Independent fixture evidence

Final scratch report: `issue391-independent-fixture-final.json` under `$TMPDIR`.
Its actual disposable Git publication commit was
`30631f0f6a222b8140aa3aaa5cded81ba425e4f9`. Seven separate CLI processes returned:

| Action | Exit | Result |
|---|---:|---|
| publish plan | 0 | planned |
| approved publish | 0 | published/managed |
| fresh status | 0 | published/managed |
| fresh deploy plan | 0 | planned |
| separately approved deploy | 0 | complete/managed |
| fresh status | 0 | complete/managed |
| duplicate approved deploy | 0 | complete/managed |

The controlled executable recorded exactly one start. Its own persisted state
and exact publication commit survived status/duplicate checks. This is real
Git/Compose rendering and public-process orchestration with a **synthetic runtime**,
not a second real application deployment or Homarr qualification.

## Completed verification

All Python commands used `PYTHONDONTWRITEBYTECODE=1 python3 -B`.

- Final operation + independent fixture + ABS catalog/installer + new driver
  boundary batch: **49 tests passed**, exit 0 (282.342s).
- Deployment suite: every case passed across completed batches. A 38-case
  operation/deploy run under QEMU load had three pre-effect publication refusals;
  all three passed in a completed isolated four-test rerun including the new
  GuardError regression, exit 0 (148.943s). Earlier 70-case combined work also
  had one pre-effect refusal which passed standalone. These are not advertised
  as single all-green full-suite runs.
- Architecture/Compose unit tests: **56 passed**, exit 0.
- Existing Homarr unit/harness-contract tests: **40 passed**, exit 0; no live
  Homarr claim.
- Architecture and Compose checkers: exit 0, zero violations, seven managed
  projects rendered. Final compilation/diff/preservation checks accompany the
  scoped commit.

## Retained real evidence and cleanup

Under `$TMPDIR/issue391-real-install-wxtmg94a/`:
`ownership.json`, `report.json`, `attempt2-report.json`, `attempt3-report.json`,
`attempt4-report.json`, `resume-report.json`, corresponding resume ownership
records, source archives and the private owned VM disk preserve actual attempts.
A separate `issue391-m3-isolation-diyz4ebr/` contains the successful daemon
prerequisite probe and its private ownership/disk evidence. Never delete these
by a broad name/label selector; inspect their manifests first.

The last guest report read back zero containers, absence of exact network ID
`a8676369bad2c11614b734c6cd152e3b3338924f927563f58c9dcba275032af3`, and absence of its
exact archive mount IDs 58 and 87. Every owned QEMU process was retired; a final
process check found only the preexisting host dockerd, not QEMU. Private disks,
fixture SSH keys, seeds and source evidence remain intentionally preserved under
mode-0700 roots. No Homarr API key or application image was created/observed by
the real failed flow because it never reached that stage.
