# Shared installation: publication and separately approved deployment

Authority: [approved scope reset](../docs/plans/2026-12-17-issue-391-scope-reset.md)
and [delivery assessment](../docs/plans/2026-12-17-issue-391-delivery-assessment.md).

`catalog.install_operation.plan(request_json, backend_config, stage="publish")`,
`execute(request_json, approval_json, backend_config)` and
`status(request_json, backend_config)` are the shared terminal/admin backend.
Requests use closed versioned schemas: legacy `schema_version: 1`, or explicit
Homarr-free basic `schema_version: 2`. The compatibility-named `InstallRequestV1`
parser accepts both; v1 canonical bytes/digests remain unchanged. Backend configuration is
trusted server-side configuration, **never browser input**. No credential or
credential-file input is accepted in a request, approval or plan.

## Explicit basic application installation (v2)

The [starter delivery decision](../docs/plans/2026-12-19-starter-catalog-delivery.md)
supersedes Homarr completion as a basic-install gate, not historical v1 semantics.
Use the same public operations and separate approvals below, with
`schema_version: 2` and exactly these request options:

```json
{
  "options": {
    "application_origin": "https://audiobooks.wildstone.home.arpa",
    "timezone": "America/Chicago"
  }
}
```

All other required request fields and reviewed ABS storage bindings remain the
same as v1; see `schemas/install-request-v2.schema.json`. There is no board picker,
Homarr origin/key, initial account, OIDC, library or integration input in basic
requests. Extra options refuse. `install_state_root` remains mandatory for deploy;
`homarr_key_file` and `credential_provider` are unnecessary and never consumed by
basic planning, execution, fresh status or duplicate read-back.

Basic plans and successful publication/deployment/status results explicitly carry
`schema_version: 2` and `installation_mode: "basic"`. Basic plans have no Homarr
fields or effects. Publication lists exact reviewed catalog file paths/hashes/modes,
without inline source contents; the existing catalog's historical optional
navigation declarations are preserved in the published bytes, not changed or
shown as basic integration intent. Deployment still shows exact nonsecret runtime
configuration bytes and the complete selected image/storage/route authority.

A v2 `result: "complete"` means **basic runtime readiness only**, with
`install_phase: "basic_ready"`, never legacy hub-inclusive completion. Its receipt
has schema version 2 and the distinct `basic_ready` final phase. Old v1 `complete`
receipts and config bytes cannot be reused, relabeled or migrated into v2. Existing
integration receipts or partial files refuse without changes. Every incomplete
basic phase requires manual recovery; no automatic replay or repair is added.

The ABS adapter reuses the pinned Compose, four writable app-owned roots, two
existing read-only archives, private external network, exact image/mount checks
and health read-back. Its version-2 durable env has no Homarr values. It does not
create accounts or inspect/complete the setup wizard. Native first-run state is
valid; health does not assert whether accounts already exist. Fresh status and
exact duplicate execution recheck health/config/storage/publication without
starting Compose again or performing any Homarr GET/POST.

The completion `handoff` contains the planned URL with `url_status: "unverified"`,
`manual_setup: "pending"`, four app-owned backup roots, external media inventory,
and recovery limitations. `handoff.private_access` is a **fresh, optional host-side
observation**, separate from basic runtime readiness. Discovery uses the existing
runtime read transport and the already selected application's exact container,
project/service labels, reviewed image and bind mounts, healthy state, no published
ports, and current `wildstone-routing` network identity/IPv4 membership. It then
performs only anonymous `GET /status` on that observed IPv4 and canonical port 80.
The pinned ABS route reads initialization/settings state; no account is created,
claimed or enumerated. Either initialized or uninitialized native state is valid.
No request-provided URL is fetched. The existing bounded process supervisor caps
the probe at five seconds, with bounded response/output and no redirects/proxy
environment; publisher and runtime transport deadlines remain unchanged.

On success, `private_access.status` is `available`, with nonsecret `host_endpoint`
(address, port, network), `native_status: "verified"`, `local_url`, an operator-filled
`tunnel_command` and instructions. The documented loopback SSH-forward
software path passed isolated qualification (evidence below), making it the
supported private first-run path. Your actual client SSH connection remains unverified:
`ssh_forward_status: "unverified"` and `operator_handoff_usable: false` are
per-client observations, not a software qualification failure. An available
host endpoint and verified native status do not prove that your client connected;
software qualification must not coerce these fields to success. Synthetic tests
and the earlier test-only HTTP relay alone do not qualify the SSH path.

On missing IP/network authority or any discovery/native-probe failure, access is
`unavailable`, with no endpoint or tunnel command. Already verified `basic_ready`
remains honest; the result can still be `complete` for runtime readiness only.
No deployment is replayed, no receipt is rewritten, and no repair is attempted.
Fresh status and exact duplicate execution rediscover rather than caching container
addresses. Ephemeral addresses are absent from plans, approvals and receipts.
Runtime/config/storage failures still retain their existing recovery semantics.

### Isolated basic-install software-path evidence

The first complete opted-in isolated manual development experiment,
[run 50745779997](https://github.com/Wildstone-Systems/wildstone-homelab/actions/runs/50745779997),
passed at exact commit
[`eff3c064da110d3dd85e47a9b895d013cea4d919`](https://github.com/Wildstone-Systems/wildstone-homelab/commit/eff3c064da110d3dd85e47a9b895d013cea4d919).
This covers the isolated basic installation, real documented loopback SSH
forward, native first-run access without account initialization, port-conflict
handling, UI restart/fresh status, duplicate read-back and owned cleanup.
It is software-path qualification, not evidence that your client connected or
that the planned HTTPS endpoint works, and not whole-product release clearance.
Full required CI, endpoint recreation/rediscovery qualification, repeated-run
reliability and independent spec/quality review remain delivery gates. Recreation
is the next isolated slice, not a result established by this first pass. Actual
client SSH access and planned HTTPS remain unverified; no household installation,
full-host inventory or legacy Homarr integration qualification is claimed.

### Operator-started private first-run tunnel (v2)

After **Fetch fresh status** (or shared `install-status`) reports private access
`available`, run its command on your trusted client. Its shape is:

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:VERIFIED_CONTAINER_IPV4:80 SSH_USER@SSH_HOST
```

Use the actual fresh observed IPv4 from the returned command, not the literal
placeholder. Replace `SSH_USER@SSH_HOST` yourself with your **authorized trusted
SSH login to this Docker host**; the catalog `host_…` ID is not a login/destination.
An existing reachable SSH server/login and permission to forward to the container
are operator prerequisites. This tool does not install/manage SSH, collect login
credentials, or select a remote machine. Verify the SSH host-key fingerprint over
a trusted channel; do not bypass host-key checking. Before connecting, confirm
forwarding is authorized. If denied, stop and ask your host operator;
do not change server policy or disable trust checks to obtain access.

Keep the command running in the **foreground** and open `http://127.0.0.1:18765`
on that same client. Ctrl-C closes the tunnel; closing the terminal ends access.
The browser may offer native first-run setup, which is separate manual work, not
an installer account/initialization action. If local port 18765 is occupied,
`ExitOnForwardFailure=yes` refuses: stop that attempt and use an unused loopback
client port in **both** `-L 127.0.0.1:PORT:…:80` and the localhost URL. Do not kill
an unfamiliar process or bind to `0.0.0.0`/LAN. Re-fetch status after container
recreation or a stale/failed connection, then restart the tunnel with the newly
observed address. Never persist it as a static address or receipt field. If access
remains unavailable, investigate the host/network read-only; do not reinstall.

No Caddy route, client DNS/TLS verification, host port or public exposure is added.
The planned HTTPS hostname stays unverified; it is **not** the tunnel URL. The
standalone catalog/UI is not bundled into the foundation installer. Off-host
backup and tested restore remain separate operator work.

The remaining sections describe the original v1 path unless a paragraph explicitly
states otherwise. Separate approval, lock, custody, storage and conservative
recovery rules apply equally to v2.

## Terminal and separate approvals

Use private regular JSON input files owned by the current user, mode `0600`:

```sh
python3 -B -m catalog install-plan --backend-config /absolute/backend.json --request /absolute/request.json
# Review publication plan; write a stage=publish approval separately.
python3 -B -m catalog install-execute --backend-config /absolute/backend.json --request /absolute/request.json --approval /absolute/publish-approval.json
python3 -B -m catalog install-status --backend-config /absolute/backend.json --request /absolute/request.json

# Publication NEVER deploys. Obtain a fresh plan AFTER exact committed publication.
python3 -B -m catalog install-plan --stage deploy --backend-config /absolute/backend.json --request /absolute/request.json
# Review deployment plan; write a different stage=deploy approval separately.
python3 -B -m catalog install-execute --backend-config /absolute/backend.json --request /absolute/request.json --approval /absolute/deploy-approval.json
python3 -B -m catalog install-status --backend-config /absolute/backend.json --request /absolute/request.json
```

`install-plan` defaults to `--stage publish`. Execute selects the stage from the
closed approval, not from an implicit lifecycle transition. There is no
self-approval or combined publish-and-deploy command. Exit status is `0` for
`planned`, `published` or `complete`, and `2` for refusal/recovery required.

Approvals are closed objects; all values must match the separately reviewed plan:

```json
{
  "schema_version": 1,
  "stage": "deploy",
  "request_id": "<exact request UUID>",
  "request_digest": "<request_digest from reviewed deployment plan>",
  "plan_digest": "<digest from reviewed deployment plan>"
}
```

Use `stage: "publish"` and the publication plan's digest for publication. A
publication approval cannot deploy, including after publication has succeeded.
The versioned digest is SHA-256 over UTF-8 JSON of the entire returned plan except
`digest`, with sorted keys, no insignificant whitespace and unescaped Unicode.

## Trusted backend configuration

Existing required JSON fields remain strings:

- `repository_root`: canonical existing deployment Git repository with `projects/`.
- `catalog_path`, `catalog_source_root`: reviewed catalog JSON and bundled source.
- `known_hosts_path`, `observing_host`: assignment registry and exact host ID.
- `transaction_root`: existing private `0700`, current-user-owned publisher
  transaction directory outside the repository. All writers/recovery for one
  repository must share this root.
- `scratch_root`: trusted disposable validation directory.
- `docker_endpoint`: trusted local `unix:///...` Docker endpoint.
- `docker_executable`, `compose_executable`: absolute trusted executables; Compose
  is the direct v2 executable, not Docker. Both publisher and explicit Compose
  rendering require `2.40.3` (distribution build suffix allowed).
- `arcane_origin`: administrative navigation only; no project deep-link or mutation.

Deployment additionally requires:

- `install_state_root`: preexisting private `0700`, current-user-owned directory,
  disjoint from repository, publisher transaction root and selected storage.
  Keep this same root on every call, including fresh-process status. It stores
  small nonsecret stage receipts, **not publisher sessions**.
- `homarr_key_file`: trusted server-side private regular `0600` file containing
  the Homarr API key. Its path/value never enters request, approval, plan, result,
  process argv/environment, logs or browser DTOs. The command line references
  only the backend JSON file. Restrict backend-file access to the local backend.

Python backends can instead supply `credential_provider`, a trusted zero-argument
callable returning the key, with `homarr_key_file=None`. This is not a JSON
callable/import/plugin selector. Provider errors are redacted. Publication does
not read credentials or contact Homarr. Deployment planning reads credentials
and performs only supported Homarr GETs. It never sends a POST during planning.

## Publication contract retained

The publish plan binds full request/catalog/host, canonical repository and target,
Git parent/index, candidate contents/digests/modes, pinned images, selected storage,
route, backup/restore limitations, deferred Homarr intent and Arcane descriptor.
It only installs absent project targets; updates/adoption/reset remain separate.
Planning materializes disposable validation/publisher scratch, never app roots.
Execution rechecks under the existing publisher's one nonblocking writer lock
and uses `Publication.prepare/publish`, including exact committed custody read-back.
Inherited clean-index/worktree restrictions include unrelated dirty Git files.
No custom index observer or exhaustive runtime observer is used.

Only v3 installation policies are accepted. Every selected app-owned or external
storage root must be disjoint from the canonical deployment repository (including
an ancestor containing it), publisher transaction root, catalog source, install
receipt root and catalog/host authority files. This is checked before publication
rendering/preparation and again before deployment effects; explicit disjoint roots
remain supported. The ABS adapter also independently retains repository separation.
If changed backend configuration makes a historical publication unsafe, refuse
deployment while retaining its verified commit/classification where observable;
never repair or delete the overlapping paths.

Durable dotenv values are restricted
to ASCII letters/digits and `_./:@+,-`; whitespace, quotes, `$`, backslashes and
other unimplemented escaping refuse before publication. Application origin must
exactly match the single declared HTTPS route; this operation does not install
Caddy routing. Mountpoint/owner/mode requirements remain catalog authority.
Required external networks must already exist. Image absence is not a planning
failure: pulling the exact pinned image is an approved deployment effect.

## Fresh deployment plan and application execution

A deploy plan requires the exact managed, clean, published project rendered from
the selected catalog and request. It binds its exact publication commit, current
Git HEAD/index, absolute repository/project path, host, full model digest, pinned
images, storage identities, owner/mode/create policy, config bytes/digest,
existing config/receipt state, external-network IDs, and target runtime absence.
Stopped, foreign, conflicting or already-present containers refuse this initial
installation plan; there is no runtime adoption/update operation. After this
operation completes, exact duplicate submits are read-only completion checks.

Homarr review binds exact selected board identity, desired app fields/icon/URL,
app absence or a compatible complete receipt, and 2×2 item intent. A future app ID
is explicitly represented as a response dependency, not observed evidence.
Changed review facts require a fresh plan/approval before app mutation.

A fixed checked-in adapter registry chooses the application implementation from
the catalog ID. No request may choose an executable, adapter, import or arbitrary
options. The coordinator contains no ABS-specific names or storage logic.
Audiobookshelf's adapter reuses the existing installer config and Homarr receipt
formats, health checks and exact six-bind verification. It accepts the canonical
**published** project directory/Compose path and all six explicit roots. The four
app-owned roots may be disjoint; no common parent is synthesized. Exact equivalent
legacy roots retain the legacy config bytes and input digest. Incompatible state
or partial config files refuse without overwrite/migration or permission repair.

One writer lock covers recheck, stage recording, app execution and read-back; no
lock or live publication plan survives human approval. The adapter requires the
external routing network before any application storage/config write. It creates
only reviewed missing app-owned leaves under existing parents as `1000:1000`
mode `0750`, never archives, parents or networks. It persists nonsecret env under
the selected config root, re-renders the actual published Compose with that file
and compares the complete approved model before `up -d --wait`. The inherited
renderer restores Compose 2.40.3's omitted explicit false bind policy; deployment
comparison handles only that same documented omission.

Complete requires running/healthy service, exact image pin and project/service
labels, exact selected mounts, the supported Homarr app GET, and exact selected
board/item GET read-back. Item verification uses the pinned Homarr v2.15.0
API-key authenticated `board.getItems` GET query, not an invented REST endpoint,
whole-board PUT, database read or automatic repair. See the bundled README for
upstream source authority. Arcane is not mutated.

## Durable status and conservative recovery

`published` means exact clean committed artifacts and managed custody, not runtime
health. Missing app storage does not erase publication. `complete` includes fresh
health/storage/Homarr checks; receipt presence alone is insufficient.

The bounded install phases are `approved`, `directories`, `configuration`,
`compose`, `homarr`, `verification`, `complete`. Each effect boundary is durably
recorded first. Every incomplete phase (including torn `.new` receipt writes)
returns `recovery_required` with the known published commit/classification. This
is deliberately conservative even when some effects appear absent or healthy.
A lost final response after durable completion can return complete from a fresh
process after read-back. A death before that marker remains recovery required.

Unknown Docker/Homarr writes are **never automatically replayed, repaired,
rolled back or cleaned up**. Preserve operation evidence, app roots/data and the
legacy Homarr prepared/complete receipt. A lost app-POST response can have no
legacy Homarr receipt yet; the shared `homarr` stage marker still blocks replay.
No automatic recovery command for install effects is provided in this milestone;
manual review is required. Do not delete receipts just to make a retry succeed.
Publisher recovery remains its existing separate explicit workflow; its pending
sessions retain their original meaning and are never used for install receipts.

## Qualification and remaining milestone

Owning tests use disposable Git/catalog projects, real source/full-model Compose
rendering, explicitly synthetic labelled Docker executable fixtures and a local
supported-shape Homarr HTTP fixture. No live daemon is mutated or inspected by
the deployment tests. Fixtures are not evidence of real ABS/Homarr deployment.
The public CLI exercises publish → fresh deploy plan → separate approval →
health/exact mounts → Homarr app/item read-back → fresh-process complete status.
Tests also cover scattered roots, legacy compatibility, stale facts/approvals,
lock contention/duplicates, credential redaction, lost responses and real process
exit at directory/config/Compose/Homarr/completion boundaries without replay.

Run focused owning suites in bounded batches; see milestone-2 evidence in
`docs/plans/2026-12-17-issue-391-milestone2-evidence.md`.
Final publication runtime revalidation uses a fresh bounded read session after
Git/full-model preparation, under the same writer lock; preparation time does not
consume the final reader's independent deadline. An inherited publisher Compose
`GuardError` during execution returns conservative `recovery_required` with
unknown state and no invented commit, rather than a traceback or automatic retry.

The test-only independent clock adapter now exercises plan → approved publish →
fresh deploy plan → separate deployment approval → fresh status → duplicate in
separate CLI processes, with its own single state root and controlled executable.
It does not add a household catalog entry, client-selectable plugin or production
registry entry. Its runtime is explicitly synthetic, not a real application or
Homarr qualification.

The following is historical **legacy v1/Homarr software-QEMU evidence**, not the
current basic-install SSH-path result documented above. Its isolated driver is
available as
`PYTHONDONTWRITEBYTECODE=1 python3 -B -m catalog.tests.real_install_qualification`.
It uses the existing checksum-pinned software-QEMU guest, real Docker/Compose,
real required archive mounts, private fixture credentials and the public CLI.
**That legacy v1 qualification was blocked by the publisher's unchanged
30-second aggregate elapsed ceiling on the software-QEMU runner.** A bounded diagnostic
follow-up measured final Compose verification succeeding, followed by a Git
reader admitted with only 0.002582s and refused after the global deadline. This
was elapsed exhaustion, not a measured launch, FD, output or natural-exit failure.
That legacy run established no healthy ABS, real app/item GET, complete status
or duplicate execution. The private ownership/evidence roots are preserved; production limits
and model checks were not changed and no shared-host Docker fallback was used.
A qualified faster isolated runner is required before full real qualification.
See [the bounded measurements and exact cleanup](../docs/plans/2026-12-17-issue-391-bounded-diagnosis.md)
and [the milestone-3 evidence](../docs/plans/2026-12-17-issue-391-milestone3-evidence.md).
