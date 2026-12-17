# #391 milestone 2: deployment and status evidence

Authority: scope reset and delivery assessment in this directory. Started on
`agent/issue-391-catalog-install-preflight` at exact base
`4f6d4495ae9ff5d50e7202ded713d715ee51ec06`.

## Delivered

The existing shared operation now accepts a fresh `deploy` plan after managed
publication and requires a separate exact-digest `deploy` approval. The fixed
checked-in registry invokes the ABS installer adapter against the actual published
project/Compose path and all six explicit roots. It retains legacy config and
Homarr receipt bytes/digests when inputs are exactly equivalent. Scattered roots
are represented explicitly, not through a guessed common parent.

Preexisting external network, reviewed storage and unchanged Git/host/request/model
facts are required. Missing approved app-owned leaves and durable nonsecret config
are created before actual published-model re-render, pinned-image `up --wait`,
health/exact-mount verification, Homarr app and exact selected-board item read-back.
Homarr review includes exact board identity and complete desired app/item intent.
Publication-only behavior remains publication-only. Install markers are outside
publisher sessions, under the same existing operation lock during execution.
Fresh status distinguishes published, complete and recovery required without
replaying uncertain Docker or Homarr writes or deleting roots/data.

No parked observer/index engine is called. No household daemon mutation, real
image pull, GitHub operation or deployment push was performed.

## RED → GREEN evidence

Failures were observed before the corresponding production changes:

- Public vertical flow: initial CLI rejected deployment configuration/stage;
  after implementation, publication → separately approved deployment → fresh
  complete status and duplicate read-only submit passed.
- Direct CLI missing network: it had already created four application directories;
  network prerequisite now refuses before storage/config writes and never creates
  the external network.
- Broken server credential provider: deployment plan incorrectly returned planned;
  now provider failures redact and refuse before mutation.
- Partial durable config `.new`: planning incorrectly returned planned; it now
  preserves the partial state and refuses without creating the other roots.
- Closed deploy approval with array/object stage: backend raised TypeError;
  exact string-stage validation now returns refusal.
- Selected Homarr board replaced after review: old approval incorrectly completed;
  board identity is now digest-bound and changed facts refuse before app writes.
- Original 30-second read transport expired after a healthy deployment wait:
  completion incorrectly became recovery required. Final runtime read-back now
  uses a fresh bounded read session under the same writer lock; regression passes.
- Malformed target container ID: fresh backend status raised TypeError; target
  ID shape now fails closed with published commit plus recovery_required.

The full new deployment suite has 19 tests. It was exercised in disjoint bounded
batches (17-test initial full pass, then the two added review regressions), with
final public CLI re-execution after the review fixes. The process-death test
contains six actual child-process exits across directory/config/Compose/Homarr/
verification/completion boundaries. Incomplete markers and torn marker writes
preserve evidence; duplicate submits do not replay effects. Lost Compose responses,
lost app-POST responses and unknown board-item POST outcomes are separately tested.

## Actual public CLI outcome (synthetic fixtures only)

A final disposable Git/catalog run used real Compose rendering, synthetic labelled
Docker executable reports and a local Homarr HTTP fixture through the production
registry/installer/CLI seams. Each command below was a separate process. The
fixture repository and data were disposed afterward.

| CLI action | Exit | Observed result |
|---|---:|---|
| `install-plan` | 0 | planned, stage publish |
| `install-execute` with publish approval | 0 | published, managed |
| `install-plan --stage deploy` | 0 | planned, stage deploy, exact publication commit |
| `install-execute` with separate deploy approval | 0 | complete, managed, install_phase complete |
| `install-status` in fresh process | 0 | identical complete result |
| duplicate approved `install-execute` | 0 | identical complete result; no repeated effects |

The observed synthetic publication commit was
`f745a7c3984cf7f4ad227dbcac6e418857f317d0`, parent
`4ce9128b79ae0109f190aec2475d7f11c05d45c2`.
All later results retained that exact commit. The fixture recorded exactly
`POST /api/apps` then `POST /api/boards/items`; read-back observed item `item-1`
on board `board-1`, kind `app`, with `options.appId == app-1`. Git status was empty.
These IDs describe the local synthetic fixture, **not a live ABS/Homarr success**.

## Completed owning regressions and gates

All commands used `PYTHONDONTWRITEBYTECODE=1 python3 -B` where applicable.

| Owning suite | Observed result |
|---|---|
| `catalog.tests.test_install_operation` | 13 passed; includes original publication-only CLI and independent future-entry publication |
| `catalog.tests.test_publication` | 66 passed |
| `catalog.tests.test_publication_recovery` | 24 run, 7 existing explicit exhaustive-tier skips, remaining passed |
| `catalog.tests.test_publication_git` | all 86 passed across bounded partitions/continuations |
| installation + binding + storage-preflight + runtime-transport suites | 97 passed |
| schema + schema-hardening + render + Compose-render + offline + ABS catalog + existing ABS installer/Homarr suites | 149 passed |
| existing publication CLI suite | all 39 passed across bounded partitions/continuations |
| path-contract + contract-checkpoint + catalog CI suites | 28 passed |
| architecture boundary unit tests | 20 passed |
| Compose validator unit tests | 36 passed |
| `platform/homarr/tests/test_*.py` | 40 passed; unit/harness contracts only, not live smoke |
| `tools/architecture/check_boundaries.py` | 0 violations |
| `tools/architecture/check_compose.py` | 0 violations; 7 projects checked |

Initial combined publisher/CLI runs exceeded their outer timeouts. Every outstanding
case was rerun in smaller completed batches rather than treating partial output as
success. Publisher Git accounting mechanically checked 70 explicitly successful
initial cases plus 16 completed continuation cases against the exact 86-name set;
CLI accounting checked 11 plus 28 against its exact 39-name set, with no overlap or
missing names. The old readme assertion forbidding any tRPC path was updated to the
new supported GET-only item-read contract, backed by pinned upstream source in the
bundled README. No unrelated Git/index/runtime compatibility matrix was added.

A CLI fixture plan also refused under concurrent heavy regression load; standalone
re-execution completed the full flow. Refusal did not cause partial app mutation.
No production deadline was disabled or widened to hide this behavior. The final
read-back budget regression specifically covers a legitimate long deployment wait.

## Preservation and remaining qualification

The four initially dirty parked files remain unchanged and unstaged. Start hashes:

```text
0eb1d1c6f6a7f9f7c8d5f3fe6a3d0f90e27458153644aaa3a9bfb071afc6a0b8  catalog/runtime_observation.py
8f4e04d3d87c6b02a122c693e2cc1d2b0f36664baf022f8642bf2b335a65c823  catalog/tests/test_runtime_observation.py
d44a79bf90a41257e604606238ed04b6606f5180773224aaa8c12aa32decd6b9  docs/plans/2026-12-16-issue-391-catalog-installation-contract.md
c03f65481d9e907ea18eef782549bdc41318af81cc9231a4bf53c1d8e96b72d4  docs/plans/2026-12-16-issue-391-runtime-field-matrix.md
```

End verification matched all four exact hashes and excluded all four paths from the
staged set. All seven scoped Python files compiled without writing bytecode;
staged and worktree `git diff --check` passed. Added-line scans found no shell
injection, unsafe deserialization or hardcoded credential assignment. The only
new production `exec` loads a fixed checked-in registry path, never request input.
Scope-reset and assessment authority documents were not edited.

Milestone 3 remains explicitly separate: isolated real ABS/Homarr qualification of
the published-project adapter and new supported GET verification, full deployment
qualification for a second independent registry adapter, and independent review/
current-head PR gates. The initial deployment seam refuses already-present runtime
rather than adopting it. Incomplete stages conservatively require manual review;
there is no automatic install recovery/repair/rollback or data cleanup command.
