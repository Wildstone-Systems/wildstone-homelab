# Shared installation: approved publication (milestone 1)

Authority: [approved scope reset](../docs/plans/2026-12-17-issue-391-scope-reset.md)
and [delivery assessment](../docs/plans/2026-12-17-issue-391-delivery-assessment.md).

`catalog.install_operation.plan(request_json, backend_config)`,
`execute(request_json, approval_json, backend_config)` and
`status(request_json, backend_config)` are the shared terminal/admin backend.
Requests use the existing closed `InstallRequestV1` schema. The trusted local
backend supplies configuration; **never accept backend configuration from a
browser**. No credentials or credential-file inputs are part of these DTOs.

## Terminal

Use private regular JSON input files owned by the current user, mode `0600`
(the existing catalog CLI convention):

```sh
python3 -B -m catalog install-plan --backend-config /absolute/backend.json --request /absolute/request.json
# Review the entire returned plan. Separately write an approval JSON file.
python3 -B -m catalog install-execute --backend-config /absolute/backend.json --request /absolute/request.json --approval /absolute/approval.json
python3 -B -m catalog install-status --backend-config /absolute/backend.json --request /absolute/request.json
```

Exit status is `0` for `planned`/`published`, `2` for refusal/recovery required.
There is no self-approval, implicit publication, deployment or Homarr command.

Backend JSON has exactly these fields (all strings):

- `repository_root`: existing canonical deployment Git repository with a
  `projects/` directory, initially without the selected target.
- `catalog_path`, `catalog_source_root`: reviewed versioned catalog JSON and
  bundled source root.
- `known_hosts_path`, `observing_host`: existing assignment registry and exact
  host identifier.
- `transaction_root`: existing private `0700`, current-user-owned publisher
  transaction directory, outside the deployment repository. Use the **same**
  transaction root for all writers/recovery against that repository.
- `scratch_root`: existing trusted disposable validation directory.
- `docker_endpoint`: trusted local `unix:///...` Docker endpoint.
- `docker_executable`, `compose_executable`: absolute trusted executable paths;
  Compose is the direct Compose v2 executable, not the Docker CLI binary.
- `arcane_origin`: trusted administrative navigation origin, not a project link
  or an Arcane mutation endpoint.

Tools/catalog/backend/local administrator are trusted. The installed `docker
compose` used by the inherited publisher and the explicit Compose executable
must be the reviewed Compose `2.40.3` (distribution build suffix allowed).
Unsupported versions refuse; this operation installs or repairs nothing.

The approval JSON is a closed object:

```json
{
  "schema_version": 1,
  "stage": "publish",
  "request_id": "<exact request UUID>",
  "request_digest": "<request_digest from reviewed plan>",
  "plan_digest": "<digest from reviewed plan>"
}
```

The versioned plan digest is SHA-256 over UTF-8 JSON of the entire returned plan
except `digest`, with sorted keys, no insignificant whitespace and unescaped
Unicode. It binds the full canonical request/catalog tuple/host, exact candidate
file contents/digests/modes, desired configuration, image pins, selected storage,
route, backups/restore limitations, deferred Homarr intent and Arcane descriptor,
Git parent/index/absent target, relevant mount/permissions and required network
identities. The human-readable `publication` object also binds the canonical
absolute repository root, `projects/` namespace and target destination: identical
Git histories in different repositories require different approvals.
Free-space thresholds are rechecked, not exact volatile free bytes.
Shared ancestor ctime and unrelated containers are not approval evidence.

Planning materializes only disposable private validation/source/publisher
scratch; it leaves Git/index, app roots, existing data and runtime unchanged.
No lock or candidate survives human review. Execution recomputes the full plan
under the publisher's one nonblocking writer lock, requires exact approval, then
rechecks storage/runtime and invokes existing `Publication.prepare/publish`.
The publisher does its existing exact parent/tree/blob/mode/custody read-back.
Its inherited clean-index/worktree and unsupported-repository restrictions still
apply, including unrelated dirty Git files. A new Git parent requires reapproval.

Only v3 reviewed installation bindings and supported nonsecret durable dotenv
values are accepted. Current durable values are restricted to ASCII letters,
digits and `_./:@+,-`; whitespace, quotes, `$`, backslashes, controls and other
unimplemented escaping refuse before publication. The single declared HTTPS
route must exactly equal `application_origin`; arbitrary routes are not created.
Required host mountpoints/ownership/modes remain catalog authority. Missing
application-owned leaves are planned, **never created** here. Target-project
containers in any state conflict. Required external networks must already exist.
Pinned images need not be local: any pull belongs to later approved deployment.
Existing project update/adoption/reset is not exposed by this new-install seam.

## Status and recovery

`published` means exact rendered files, clean committed Git state and `managed`
custody, with the target's exact publication commit and parent. Status is a fresh
observation, not an installer receipt. It is not `complete`, health evidence or
Homarr evidence. Published-artifact or custody divergence refuses; changing a
deferred Homarr selection does not establish or invalidate deployed Homarr state.
An absent or changed app storage path is not itself a claim that publication disappeared.

Pending publisher sessions or ambiguous writes return `recovery_required`, keep
journal/candidate evidence, close retained descriptors and release the lock.
Neither execute nor status automatically replays an uncertain write. Use the
existing `python3 -m catalog recover --help` / `Publication.recover` workflow for
explicit publisher recovery; it retains its standalone lock and refuses unknown
states. Do not remove transaction evidence to make a retry succeed. Concurrent
operations refuse promptly rather than queueing across approval.

## Qualification and remaining gates

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest catalog.tests.test_install_operation -v
```

Tests invoke real Git and real Compose source/full-model validation in disposable
repositories, with **synthetic trusted Docker executable reports**. The disposable
ABS catalog adjusts archive mountpoint/owner requirements for local fixture
paths; this is not household mount or runtime qualification. A separate tiny
`future-clock` source/metadata/model exercises the same generic operation. Its
synthetic pinned image is never pulled. Tests cover CLI plan/explicit approval/
publication/fresh-process status, deterministic full digest, closed input/options,
stale approval facts, stopped-container conflict, pending/ambiguous evidence,
writer locking, lost response read-back and unrelated host/fleet churn.

Remaining milestone: fresh deployment approval bound to published commit, the
explicit-root ABS adapter, durable configuration, real isolated runtime/health,
and duplicate-safe Homarr app **and board-item** read-back. Deployment remains
unimplemented/refused; no containers, networks, application directories, app
configuration or Homarr objects are created by this milestone.
