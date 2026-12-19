# #391 bounded diagnosis: measured publisher elapsed-budget exhaustion

Status: **diagnosis completed; real application qualification remains blocked**.
Source under diagnosis: `40bcc5d7be1324f0e85895e55997aaaa6c2f7214`.
No production code, limit, model check, image pin or catalog digest changed.

## Question and method

The preserved failed attempt stopped at
`compose_bind_guard._run_compose_with_deadline`, line 345. That line follows the
shared `failed` predicate: either the remaining stream deadline became nonpositive
(lines 322–324), or adding a chunk would exceed its stream ceiling (337–339).
Launch refusal, child exit/stderr refusal and child-wait timeout take different
branches. The old report contains the traceback but no old-frame local values;
its exact local values cannot be reconstructed after that process exited.

One bounded diagnostic boot used a **copy**, not the original failed VM disk.
Before copying, exact device/inode, owner, regular-file/link-count and retired
QEMU ownership were rechecked. The original disk SHA-256 was identical before
and after the entire diagnostic:
`abfd3a9082236ef4affe08f505f553c715d0d6d41b4a4d109828dd35e08a1ef7`.
The guest remained software-TCG, two virtual CPUs and 3072 MiB; no KVM, shared
host Docker mutation, new privileged daemon, household data or credential was used.

The guest received a tracked-tree archive of the exact source commit. Private
scratch-only instrumentation inserted observation callbacks into copies of the
existing Compose and shared subprocess supervisor functions. Removing those
callbacks recovered the exact original ASTs. It did not change expressions,
limits, deadlines, arguments, environment or model validation. Observations
included budget identity/age/remaining allowances, subprocess count/time/output,
FD type/identity, actual child wait status, return code, stdout/stderr lengths,
and refusal-boundary locals. No command operands, environment values, credential,
request body or file contents were logged by the observer.

No old uncertain operation was executed. The diagnostic created a fresh repository,
request UUID, owned roots, two real required tmpfs archive mounts and one owned
external network, then ran public plan and separately approved publication in
separate processes. It stopped before application deployment and did not retry
that approval.

## Actual public outcomes

| Stage | Exit | Wall seconds | Outcome |
|---|---:|---:|---|
| `install-plan` | 0 | 36.576826 | planned |
| `install-execute` with fresh publish approval | 2 | 45.881084 | refused, unchanged, no commit |

Request UUID: `aada7112-5081-45fd-a2f5-b49748c1e9f9`.
Fresh baseline/verified post-refusal HEAD:
`ac9f84cfa8cad22a86a2b1b148b54dd2502b36a9`; post-refusal Git status was empty.
Plan digest: `6e34ff21b87619fdfed108bba686f70a068b10e2ed73210c2b9a1e220783db0c`.
The actual catalog v3 digest, pinned ABS image and admin-navigation-only Arcane
descriptor were retained in the report. No app directories or containers were
created. No Homarr key, image health, app/item GET, completed status or duplicate
application execution was reached or claimed.

The wall durations above include work outside the publisher budget. They must not
be confused with the **publisher's shared 30-second elapsed budget** below.

## Measured failure category

The execution publisher budget (`B2`) retained its existing 30.0s elapsed and
30.0s aggregate-subprocess limits. Subprocess remaining values below are charged
counter snapshots; the active child is charged by its following finish step.
Key observations:

| Boundary | Publisher elapsed | Global remaining | Subprocess remaining |
|---|---:|---:|---:|
| preparation returned | 18.656963s | 11.343037s | 18.178135s |
| publication entered after required revalidation | 22.735026s | 7.264974s | 18.178135s |
| final Compose verification launched | 27.730816s | 2.269184s | 13.878302s |
| final Compose verification returned | 29.278524s | 0.721476s | 13.878302s |
| final observed Git launch admission | 29.996926s | 0.003074s | 11.792007s |
| Git stream-deadline refusal | 30.002541s | -0.002541s | 11.792007s |

The final Compose child returned **0**, 2631 stdout bytes, **zero stderr**, with
`failed == false`. Its admitted local allowance was 2.269532s. All five observed
Compose-verification children in execution returned 0 with empty stderr; no
stream overflow, launch refusal, FD failure or natural signal failure was observed.
Their passed descriptors were open regular files (plus the intended directory FD
where required). The inherited-FD launch path therefore worked in the actual
publisher, not just in the earlier standalone probe.

The subsequent Git `rev-parse` was admitted with only **0.002581934s**. At
`publication._run_bounded_process` line 2334, its actual remaining local time was
**-0.001815142s**, global remaining time **-0.002540808s**, stdout/stderr counts
zero, and non-reaping child observation showed it **still running**. Cleanup then
retired the owned child. There was no natural nonzero exit or signal causing
this refusal. At that boundary the operation had used 55 subprocess admissions,
48 completed Git calls, 16864 combined output bytes and 18.207993s of charged
subprocess time: the decisive exhausted resource was **aggregate elapsed time**,
not subprocess-time, command-count or output capacity.

Observer callback overhead was measured as 0.115554s across execution and
0.075949s across planning. No subtraction was used to manufacture a pass. This
instrumented attempt remains failed. Previous uninstrumented real attempts also
failed; this follow-up establishes a measured deadline failure, not a claim that
all possible runs on this hardware must fail identically.

The precise old line-345 branch was not hit in this fresh run: the final Compose
child squeezed in, and the same elapsed ceiling failed the following Git reader.
We do **not** claim to have captured the vanished original frame's locals. The
new trace directly establishes the current real-publication blocker and explains
why the refusal boundary can move with small timing differences.

## Decision and required alternative

No production defect requiring a code change was established by these measurements.
The existing configured elapsed ceiling was enforced correctly; its early
pre-namespace refusal matched the verified unchanged repository and application
state. No budget was enlarged and no source/model verification was skipped.

Stop further software-VM retries for this qualification. Continuation requires an
**explicitly approved isolated Linux/amd64 runner** with sufficient throughput to
complete this same publisher preparation, required revalidation, publication,
commit and read-back within the unchanged 30-second publisher elapsed ceiling
and its existing local/aggregate subprocess limits. A faster disposable VM or
KVM-backed guest is an alternative requirement, not an endpoint claimed to exist.
No shared-host Docker fallback was provisioned or authorized by this diagnosis.
Full real ABS/Homarr qualification remains outstanding.

## Artifacts and exact cleanup

Private root under `$TMPDIR`: `issue391-bounded-diagnosis-ebjbtv9j/`.
- `diagnosis.json`: actual CLI outcomes and per-step observer records.
- `ownership.json`: source/archive hash, base/copy identities, process and cleanup.
- `source-head.tar`: exact source archive, SHA-256
  `f2b3b313fcfa28f8522986870fa49d3d498386a3e40acdc50720ec9004e67799`.
- The copied `vm.qcow2`, fixture SSH key/seed and diagnostic evidence are preserved
  privately. The original failed disk and all prior reports remain unchanged.
- Private helper sources remain under `$TMPDIR` as
  `issue391-private-observe.py`, `issue391-guest-diagnosis.py`, and
  `issue391-bounded-diagnosis.py`; none is a production API or adapter selector.

Guest cleanup rechecked and removed exact network ID
`8c453ec4d42688c978bf105ecf8b501511c747e418a4c7d16542c31f7624c12c` and exact mount IDs
62 and 92, then read back zero containers and absent resources. Owned copied-VM
QEMU PID 1885533 exited and was independently verified absent. The original disk
was independently rehashed after cleanup and still matched. The four parked
worktree files also retained their exact initial hashes and unstaged state.
