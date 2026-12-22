# Unified catalog project custody

This is the canonical operator contract for catalog projects. The Arcane,
architecture, product, and recovery runbooks link here instead of defining a
second ownership model. These procedures are review material; they do not
authorize a live deployment.

Project metadata v3 adds a closed reviewed installation policy for every bind.
Clients select only canonical printable-ASCII absolute host paths for the exact
declared binding IDs and a reviewed canonical time zone. V3 storage, mount, and
policy paths reject non-ASCII, control characters, backslashes, traversal,
repeated separators, and trailing separators in both JSON Schema and runtime
validation. Binding kind, target, access, creation policy, ownership, mode,
mountpoint/source/filesystem evidence, and free-space minimum remain catalog
authority and are compared exactly with the rendered checked-in policy before
fresh publication, update, reset, or classification. Rendering writes one
selection map into the fixture environment, normalized Compose model, and
metadata before repeating the full real-Compose model equality check. Metadata
v1 and v2 remain supported with their existing path behavior for existing
non-installation projects.

## Read-only installation storage evidence (issue #391 slice 3)

`catalog.storage_preflight.inspect(reviewed_policy, selections)` returns an exact
frozen, bounded evidence record. `revalidate(evidence, reviewed_policy, selections)`
returns `None` only after a new complete observation matches; failures raise a
fixed redacted `StorageRefusal`. These are internal privileged-backend seams,
not DTO parsers: the caller must derive the exact `InstallationPolicy` from the
validated, reviewed v3 catalog metadata, never from client policy. Selections are
exact `RenderBindings` containing the request's paths. No policy-weakening knobs,
filesystem-root overrides, injected observation providers, or mutating operations
are exposed. Full policy syntax uses the same parser as `ProjectMetadata`, and
complete, unique, canonical ASCII, disjoint path selections use the production
renderer validator. Returned authority and paths are copied, not caller aliases.

Every directory component is opened without following links, fingerprinted by
stable device, inode, type/mode and UID/GID, and pinned during observation.
Ordinary entry creation/deletion in mutable application storage or shared
ancestors changes directory ctime, not path identity; directory mtime/ctime is
therefore not compared. Ephemeral private evidence uses those five identity
fields directly, preserving the existing public operation-plan chain and approval
digest shape, including GID. This does not change immutable catalog,
configuration, Git or receipt file content/ctime custody checks.
An absent application-owned leaf requires its exact existing parent; required
external paths never become planned-absent evidence. Existing directories must
match declared owner/group/mode and the application's UID/GID DAC access, not
just inspecting-root access. Final-directory aliases are refused. No directory
contents are recursively scanned. Kernel mountinfo is read through one retained
read-only descriptor and matched to each final/parent descriptor's kernel mount
ID and device. Evidence includes the effective mount record (ID, parent ID,
device, root, exact mountpoint, source, filesystem, mount/optional/super options).
Exact mountpoint, source and filesystem requirements are enforced when declared.
`read_only` is application bind policy: an external read-only input may live on
a writable or read-only host filesystem. Application-owned writable paths (or
the exact parent of a missing create-leaf path) require `rw` in both per-mount
and superblock options, and a clear `fstatvfs.f_flag & ST_RDONLY`. Malformed or
contradictory option lists refuse. Evidence retains both option lists and the
relevant statvfs read-only flag; changes require fresh evidence even for external
read-only binds that remain permitted under either host access mode.
Free bytes are recorded when required and must still meet the threshold, while
filesystem identity remains exact; harmless free-byte variation is not drift.

One bounded call comprises forward capture, semantic authority/mount checks,
reverse observation, then final authority/mount/namespace/component-metadata
checks, including no-follow named-edge reopening under retained parent
descriptors. It ends at the last retained-path/metadata/deadline check, not at deployment.
This is point-in-time evidence, **not atomic multi-object isolation, a writer
fence, or post-return immutability**. There is no hostile-root or transient
permission-change attestation: changes restored before observation are not
promised detectable. Later approved deployment must
revalidate immediately before its first mutation. No plan, approval, publication,
adapter, Docker, network, Homarr, or CLI behavior is added by this slice.

All passes share cumulative byte, entry/work, syscall and monotonic-time budgets:
64 MiB charged bytes, 32 million charged entry/work and syscall units, and ten
seconds. The inherited renderer/timezone validator is conservatively charged its
whole authority-work ceiling plus bounded binding-comparison work on each call,
even with a warm cache. Mountinfo additionally caps each read at 2 MiB and 16,384
entries. At most 4,096 component descriptors are pinned (plus mountinfo and
transient traversal/fdinfo descriptors); exhaustion refuses. Unconditional FD
cleanup is outside the observation deadline/work ceiling and itself bounded by
the descriptor count. Kernel filesystem calls cannot be preempted by Python;
an over-deadline syscall refuses when it returns. No hard real-time completion
claim is made for an unresponsive filesystem.

**Bootstrap reuse assessment:** `bootstrap/preflight.py`'s `_descriptor_path`,
`_fingerprint`, `_path_unchanged`, `_read_fd`, and `findmnt` probe were inspected.
They allow a nearest existing ancestor rather than only a missing leaf, lack
cumulative syscall/deadline accounting, omit mode from the comparable fingerprint,
and use a general command runner with buffered output. Direct reuse cannot meet
this contract. Extracting and retrofitting them would change bootstrap's existing
missing-path/command/diagnostic behavior and broaden this read-only catalog slice.
Bootstrap is deliberately unchanged; no general storage framework is introduced.
Only the existing v3 policy parser is extracted within `catalog/schema.py` for
shared production validation, without changing metadata behavior.

Qualification (isolated temporary fixtures and real local read-only observation;
no host mounts or application deployment):

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest catalog.tests.test_storage_preflight -v
```

The suite crosses every captured mutable source with later observation phases,
including final validation, accepts ordinary directory namespace activity and
ctime-only restoration, and refuses current owner/mode/path/mount/space changes
and late earlier-path replacement. It charges exact cumulative budget boundaries,
injects every observed read I/O call failure, rejects hostile
DTO/container/evidence shapes without callbacks, and checks descriptor cleanup
on success, refusal and interruption. Every storage-only case runs under process,
network and publication-mutation tripwires. The reviewed Audiobookshelf policy
and future source/filesystem-policy fixture are included. The public regression
below additionally uses inspected owned Git/Compose-config and synthetic runtime
fixtures to verify fresh API/CLI status and duplicate execution during ordinary
storage namespace activity, without extra Compose startup or receipt rewrites:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest catalog.tests.test_storage_status_churn -v
```

## Read-only installation Git evidence (issue #391 slice 4a)

`catalog.git_observation.observe_project(...)` is an internal backend prerequisite,
not the installation plan/approval API. It observes an existing canonical absolute
repository, catalog/source authority, known-host registry and private publication
transaction root. It returns frozen slot-only records containing exact HEAD,
parents and tree, logical/physical index digests, retained repository/project
namespace identities, index/worktree cleanliness, target
custody state, last project commit, committed file paths/blob IDs/Git modes/byte
counts/SHA-256 digests, catalog tuple and desired/observed configuration digests.
No file contents, raw Git output, credential references or application data are
returned. `absent` means no target in HEAD, index, filesystem or classifier
report; it is distinct from `managed` and an uncommitted `pending` project.
`dirty`, `modified` and `custom` remain observations, not permission to publish.
Invalid authoritative metadata, wrong-host authority, malformed or contradictory **any-project**
classification, duplicate identities and unavailable evidence raise the same
fixed redacted `ObservationError`. The existing Arcane observer, catalog parser,
project validator, renderer and pure state classifier remain semantic authority.

Any child of the configured private transaction root sets `publication_pending`,
including a malformed journal, orphan session or unknown entry. This deliberately
conservative signal blocks later automatic planning approval; it does not parse,
retire, recover or clean pending evidence. The root must already exist with the
publication contract's owner and mode 0700. This observer neither acquires the
installation lock nor fences external writers; its eventual canonical-plan caller
must do so and refuse pending evidence or unsuitable states.

Git runs only a closed read-command grammar through the existing bounded process
supervisor, with fixed executable, sanitized environment, no optional locks,
replacement refs, lazy promisor fetching, hooks, maintenance, credentials, shell
or ambient Git variables. Signature display is fixed off (`log.showSignature=false`)
and OpenPGP/SSH/X.509 verifier programs are pinned to `/bin/false` in the observer,
Publication and Arcane Git transports. Signed history remains observable without
running configured verifiers; the snapshot makes no signature-authenticity claim.
Qualification uses a real scratch SSH-signed commit and a trusted private
invocation-only recorder, not an untrusted verifier or external service.
Missing promised objects refuse without fetching or writing the object database;
the real partial-clone sabotage test exercises this.
Both Git directory and worktree are bound to retained no-follow descriptor chains;
only those descriptors and the sealed index copy described below are inherited.
Shallow/grafted history refuses exact-parent
claims. No `Publication.prepare`, `write-tree`, staging, commit, refresh, `status`
or `diff-files` is used. In particular Git status/diff-files can run repository
clean filters, so cleanliness instead compares parsed HEAD/index entries and
bounded descriptor-read file bytes/modes. Untracked content, including ignored
content, conservatively makes the whole worktree unclean. Unsupported objects,
unmerged indexes and noncanonical names refuse rather than being silently omitted.

Before **any** Git subprocess, the observer opens and retains `.git/index`
without following links, reads it descriptor-relatively under the existing
4-MiB file ceiling, verifies its checksum and parses entries, padding and exact
extension boundaries. Its checksum/object-ID width must also match the pinned
HEAD before any index consumer. The supported subset is SHA-1/SHA-256 index versions 2/3,
regular stage-zero entries and a structurally validated `TREE` cache extension.
Split-index `link`, version 4, sparse indexes, unknown extensions and malformed
structures refuse without invoking an index consumer. `core.splitIndex` is not
authority, nor is the presence of `sharedindex.*`: unreferenced shared files do
not prevent a supported ordinary index observation. No conversion or repair runs.

Git `ls-files` can freshen a referenced shared index's mtime/ctime even with
optional locks disabled. Therefore validation alone is insufficient: all observer
Git calls, including those delegated by Arcane classification, receive an exact
byte-for-byte **sealed anonymous memfd** index through a controlled
`GIT_INDEX_FILE=/proc/self/fd/<fd>`. The original source descriptor is retained but
never inherited. Kernel write/grow/shrink/seal seals are verified before Git can
run; unavailable memfd/sealing support refuses without an unsafe fallback. This
private copy is not an index rewrite, and its bounded copy bytes are charged to
the operation budget. A named-index swap or same-inode rewrite at child launch
cannot redirect a reader to a split index and touch its shared file.

The retained original and its named entry are checked before and after every Git
call. Initial/final baselines and the final observation boundary reread original
content and finish with another retained/named metadata check after the read.
Device/inode, type/mode, link count, size, mtime and ctime must match the original
evidence; races refuse without repairing either index. These checks use the same
bounded operation and point-in-time boundary described below, not a later
independent observation or a writer fence.

The existing Compose renderer may materialize private disposable scratch for
validation; no replacement renderer or no-materialization requirement is added.

One operation shares 90 seconds, 1,024 Git calls/32 MiB Git output, 1,032 total
subprocesses/48 MiB combined output, 90 seconds aggregate subprocess time and the
inherited finite filesystem/object budgets (65,536 entries, 4,096 file reads,
64 MiB charged filesystem bytes). Each Git child additionally retains the supervisor's local
10-second/4-MiB output ceiling and whole-group cleanup on success and failure.
The whole tracked tree/index caps at 4,096 regular entries; committed target
files retain the schema's per-project bounds. Callers may supply only an exact
`OperationLimits` record through `operation_limits`, with nonnegative built-in
integer count/byte ceilings and finite positive built-in numeric time ceilings
that only reduce these limits. Fields are copied once into a private record before use.
The mutable `operation_budget` argument has been removed: caller deadlines,
clocks, counters, locks and active-subprocess state are never accepted or read.
Each call issues its own fresh zero-counter budget and monotonic deadline;
exhausted Git-call limits refuse before launching another subprocess. Later
caller mutation of the original limits record cannot extend the private budget.
Large repositories or many projects can exhaust aggregate work before individual
project ceilings;
this is a refusal, not partial evidence. Kernel filesystem calls cannot be
preempted; deadlines are checked when calls return and cleanup is finite but may
extend past the observation deadline.

The explicit final boundary checks retained project/template content in forward
and reverse passes, metadata and namespace, catalog/host authority, private entry
identity, whole tracked worktree, HEAD/tree/parents and logical/physical index,
then performs a final project/template metadata/namespace and caller-visible
ancestry sweep followed by the final index content/retained-and-named metadata
check in that same boundary. Same-inode rewrites/restorations are checked with ctime as well as
content. This is bounded **point-in-time evidence, not atomic multi-object
isolation or post-return immutability**. A mutation after an object's last check,
or a change that restores all observed kernel evidence, is outside that claim.
Fresh approved publication/deployment must observe again under its writer fence.
No canonical plan, approval, publication/recovery, bindings, runtime, Homarr or
application-state mutation is added here.

Qualification uses real disposable repositories and the production observer:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest catalog.tests.test_git_observation -v
```

## One project root and one classifier

Every durable project definition has exactly one canonical path:
`/srv/wildstone/config/projects/<project>`. There is no durable secondary
project root. The canonical project bind is read-only. Arcane's Compose
definition declares no `.git`, repository, Git credential, private key, or
repository write bind; that withholds direct declared bind authority only. It is
not a containment or security boundary. Arcane's writable rootful Docker socket
is **host-root-equivalent**: Arcane can ask Docker to mount, read, or write any
host path, including the configuration repository, `.git`, and credentials.
This model therefore relies on operator trust, not structural prevention.
Operator policy permits Arcane to inspect or restart applications, but it must
not edit reviewed Git intent; the read-only bind expresses that policy without
containing the Docker socket.

The exact state vocabulary is `managed`, `modified`, `custom`, `dirty`, and `pending`.
Their meanings are:

- `managed`: committed bytes, metadata, catalog tuple, and desired digest all
  match the bundled catalog.
- `modified`: committed catalog provenance remains, but the committed project is
  an intentional local derivative of that catalog entry.
- `custom`: the committed project has no catalog provenance.
- `dirty`: tracked, staged, or untracked bytes differ from the committed project.
- `pending`: canonical project bytes exist but no completed custody commit owns
  them yet.

`invalid` is the fail-closed report result, not a project state. Invalid input,
an unknown or unassigned host, duplicate/colliding custody, unreadable metadata,
or an ambiguous observation has precedence over every state and fails closed.
`publish`, `adopt`, and `reset` are deliberate actions, not states.

## Decisions are explicit

**Keep** means preserve the current bytes byte-for-byte and make no custody
change. Inspect only bounded private diff evidence under
`/srv/wildstone/private/catalog-diffs`; never put diff content in CI, Git,
chat, or public evidence. A reviewed change may **publish or adopt** through the
publisher. A **deliberate reset** requires an exact reviewed commit and an exact
private diff review. No inferred adoption is permitted: Arcane edits, matching
bytes, or a successful status read never imply adoption.

Publication never deploys or restarts containers and never mutates application
data. It changes only canonical project configuration and its one local Git commit. Deployment is a separate approval after classification
and exact commit read-back.

## Writer fence and current CLI

One root-owned transaction lock, `/run/lock/wildstone-catalog.lock`, covers the
whole prepare/publish/reset/recover decision. The Arcane writer fence stops
Arcane and verifies it stopped before source relocation; Arcane remains stopped
through publication, exact commit read-back, classification, and recovery. The
private transaction root, private quarantine, private source custody, private
allowlist, and private diff root are distinct mode-`0700` roots outside Git,
application data, runtime plaintext, and Arcane's direct declared binds. The
rootful Docker socket can still reach them, which is why the stopped writer fence
is mandatory.

Author every custom candidate in transient private source custody, outside the
protected canonical root. This is not a durable Arcane-owned root: only a
successful publication recreates reviewed bytes at the canonical path. Replace
all angle-bracket values before running this root shell.

```bash
# catalog-source-custody-setup
set -Eeuo pipefail
umask 077
test "$(id -u)" -eq 0
cd /srv/wildstone
exec 9>/run/lock/wildstone-catalog.lock
flock -n 9 || { echo 'catalog transaction already active' >&2; exit 73; }
export WILDSTONE_HOST_ID='<enrolled-host-id>'
export REPOSITORY='/srv/wildstone/config'
export PROJECT='<project>'
export SERVICE_ID='<service-id>'
export SESSION_ID='<32-lowercase-hex>'
install -d -o root -g root -m 0700 \
  /srv/wildstone/private/catalog-source-custody \
  /srv/wildstone/private/catalog-publication-transactions \
  /srv/wildstone/private/catalog-allowlists \
  /srv/wildstone/private/catalog-source-digests \
  /srv/wildstone/private/catalog-diffs
arcane=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f /srv/wildstone/config/platform/arcane/compose.yaml)
timeout 120 "${arcane[@]}" stop arcane
test -z "$("${arcane[@]}" ps --status running -q arcane)"
test -z "$(docker ps --quiet --filter label=com.docker.compose.project=wildstone-arcane --filter label=com.docker.compose.service=arcane)"
SESSION_ROOT="/srv/wildstone/private/catalog-source-custody/custody-$SESSION_ID"
test ! -e "$SESSION_ROOT"
install -d -o root -g root -m 0700 "$SESSION_ROOT" "$SESSION_ROOT/source"
export SOURCE="/srv/wildstone/private/catalog-source-custody/custody-$SESSION_ID/source"
export ALLOWLIST="/srv/wildstone/private/catalog-allowlists/$SESSION_ID"
export METADATA_CONTRACT="$SESSION_ROOT/project.metadata.contract.json"
export SOURCE_DIGESTS="/srv/wildstone/private/catalog-source-digests/$SESSION_ID.sha256"
install -o root -g root -m 0600 /dev/null "$SOURCE/compose.yaml"
sudoedit "$SOURCE/compose.yaml"
test -s "$SOURCE/compose.yaml"
CONFIGURATION_COMMIT="$(git -C /srv/wildstone/config rev-parse --verify HEAD^{commit})"
cat > "$METADATA_CONTRACT" <<EOF
{"backup":{"artifacts":["config"],"consistency":"stop","encryption":"required","retention":"operator-policy"},"catalog":null,"designated_host":"$WILDSTONE_HOST_ID","desired_configuration_sha256":"\$DESIRED_CONFIGURATION_SHA256","evidence":{"configuration_commit":"$CONFIGURATION_COMMIT","latest_restore_evidence":null,"service_id":"$SERVICE_ID"},"health_checks":[{"kind":"compose-health","service":"app"}],"persistent_storage":[{"id":"config","kind":"bind","source":"/srv/wildstone/apps/$PROJECT/config","target":"/config"}],"project_name":"$PROJECT","recovery":{"prerequisites":["configuration","secret-custody","application-data"],"restore_order":["config"],"single_writer":true},"required_mounts":[],"routes":[{"homarr":{"label":"$PROJECT","visibility":"household"},"hostname":"$PROJECT.wildstone.home.arpa","target_port":8080,"target_service":"app","visibility":"household"}],"schema_version":1,"secret_references":[],"service_id":"$SERVICE_ID"}
EOF
chmod 0600 "$METADATA_CONTRACT"
test ! -e "$ALLOWLIST"
```

The metadata contract above is complete: customize its route, storage, mount,
secret, health, recovery, and backup declarations to match the reviewed Compose
source. Keep the literal digest sentinel; the bounded command below renders
Compose with the production renderer, canonicalizes `compose.rendered.json`,
calculates the exact desired digest over both definition files, substitutes that
digest, validates the complete metadata contract, and writes the exact allowlist.
It refuses missing or malformed contracts and does not contact a registry.

```bash
# catalog-custom-source-authoring
python3 -m catalog prepare-source \
  --repo "$REPOSITORY" --source "$SOURCE" --allowlist "$ALLOWLIST" \
  --metadata-contract "$METADATA_CONTRACT" --project "$PROJECT" \
  --service-id "$SERVICE_ID" --host "$WILDSTONE_HOST_ID"
```

Continue source custody only after the generated files validate:

```bash
find "$SOURCE" -xdev -type f -exec sha256sum -- {} + > "$SOURCE_DIGESTS"
chmod 0600 "$SOURCE_DIGESTS"
```

The candidate and root-owned allowlist are absent from Arcane's direct declared
binds, but the Docker socket can bypass that layout; stopping Arcane and
verifying it stopped is the required writer fence. Keep the lock descriptor open
for the following prepare, publish, read-back, and any recovery. Restart Arcane
only after publication and classification are unambiguous, or after recovery
proves an unambiguous outcome; otherwise preserve all bytes and keep Arcane
stopped.

Use the CLI implemented and tested by `catalog/__main__.py`. The allowlist
contains only reviewed definition files; it excludes secrets, state, databases,
logs, volumes, sockets, `.git`, and application data.

```bash
python3 -m catalog prepare \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID" --project "$PROJECT" \
  --private-root /srv/wildstone/private/catalog-publication-transactions \
  --source "$SOURCE" --allowlist "$ALLOWLIST" \
  --service-id "$SERVICE_ID" \
  --catalog-source-root /srv/wildstone/config/catalog/bundled \
  --action publish
python3 -m catalog publish \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID" --project "$PROJECT" \
  --private-root /srv/wildstone/private/catalog-publication-transactions \
  --source "$SOURCE" --allowlist "$ALLOWLIST" \
  --service-id "$SERVICE_ID" \
  --catalog-source-root /srv/wildstone/config/catalog/bundled \
  --action publish
python3 -m catalog status \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID"
test -z "$(find /srv/wildstone/private/catalog-publication-transactions -mindepth 1 -maxdepth 1 -print -quit)"
"${arcane[@]}" up -d --wait --wait-timeout 180 arcane
```

For adoption, preserve the same inputs, replace `--action publish` with
`--action adopt`, then add exactly
`--adopt-source <reviewed-source-label>`,
`--diff-evidence /srv/wildstone/private/catalog-diffs/<reviewed-file>`, and
`--diff-sha256 <lowercase-sha256>`. The bounded evidence must be reviewed before
invocation. Do not invent a module-level `catalog.publication` command.

A deliberate reset is a separate two-step action, never `--action reset` on an
ordinary publication. The supported operator entrypoint is the complete fenced
procedure below. Direct subcommand invocation outside this procedure is
unsupported and refused by operator policy. There is no `--fence-confirmed`
flag: with rootful Docker authority, a caller-supplied token would be stale or
forgeable rather than a security boundary.

Replace every angle-bracket value. This complete example resets to an exact
catalog tuple; for a reviewed Git ancestor, replace the three catalog source
options on both commands with one `--reset-commit <exact-full-ancestor-commit>`.
The evidence is displayed in the private root shell, and the operator must type
its exact digest to continue.

```bash
# catalog-reset-fenced-procedure
set -Eeuo pipefail
umask 077
test "$(id -u)" -eq 0
cd /srv/wildstone
exec 9>/run/lock/wildstone-catalog.lock
flock -n 9 || { echo 'catalog transaction already active' >&2; exit 73; }
export WILDSTONE_HOST_ID='<enrolled-host-id>'
export PROJECT='<project>'
export SERVICE_ID='<service-id>'
export RESET_CATALOG_ID='<exact-catalog-id>'
export RESET_CATALOG_VERSION='<exact-catalog-version>'
export RESET_CATALOG_DIGEST='<exact-lowercase-sha256>'
TRANSACTIONS=/srv/wildstone/private/catalog-publication-transactions
DIFF_ROOT=/srv/wildstone/private/catalog-diffs
install -d -o root -g root -m 0700 "$TRANSACTIONS" "$DIFF_ROOT"
arcane=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f /srv/wildstone/config/platform/arcane/compose.yaml)
timeout 120 "${arcane[@]}" stop arcane
test -z "$("${arcane[@]}" ps --status running -q arcane)"
test -z "$(docker ps --quiet --filter label=com.docker.compose.project=wildstone-arcane --filter label=com.docker.compose.service=arcane)"
preserve_ambiguous() {
  trap '' EXIT HUP INT TERM
  printf '%s\n' 'catalog reset ambiguous: preserve lock, journal, evidence, and Arcane stopped; inspect from a separate root shell' >&2
  while :; do sleep 3600; done
}
trap preserve_ambiguous EXIT HUP INT TERM
RESET_PREVIEW="$(python3 -m catalog reset-prepare \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID" --project "$PROJECT" \
  --private-root "$TRANSACTIONS" \
  --service-id "$SERVICE_ID" \
  --catalog-source-root /srv/wildstone/config/catalog/bundled \
  --private-diff-root "$DIFF_ROOT" \
  --catalog-id "$RESET_CATALOG_ID" \
  --catalog-version "$RESET_CATALOG_VERSION" \
  --catalog-digest "$RESET_CATALOG_DIGEST")"
REVIEWED_DIFF="$(printf '%s\n' "$RESET_PREVIEW" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert set(d)=={"diff_evidence","diff_sha256","project","result"} and d["result"]=="reset-prepared"; print(d["diff_evidence"])')"
REVIEWED_DIFF_SHA256="$(printf '%s\n' "$RESET_PREVIEW" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["diff_sha256"])')"
test "$(sha256sum -- "$REVIEWED_DIFF" | cut -d ' ' -f 1)" = "$REVIEWED_DIFF_SHA256"
cat -- "$REVIEWED_DIFF"
printf 'Type the exact reviewed SHA-256 to authorize reset: ' >&2
IFS= read -r REVIEW_CONFIRMATION
test "$REVIEW_CONFIRMATION" = "$REVIEWED_DIFF_SHA256"
RESET_RESULT="$(python3 -m catalog reset \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID" --project "$PROJECT" \
  --private-root "$TRANSACTIONS" \
  --service-id "$SERVICE_ID" \
  --catalog-source-root /srv/wildstone/config/catalog/bundled \
  --private-diff-root "$DIFF_ROOT" \
  --catalog-id "$RESET_CATALOG_ID" \
  --catalog-version "$RESET_CATALOG_VERSION" \
  --catalog-digest "$RESET_CATALOG_DIGEST" \
  --diff-evidence "$REVIEWED_DIFF" \
  --diff-sha256 "$REVIEWED_DIFF_SHA256")"
RESET_COMMIT="$(printf '%s\n' "$RESET_RESULT" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["result"]=="reset"; print(d["commit"])')"
RESET_STATE="$(printf '%s\n' "$RESET_RESULT" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["state"])')"
test "$(git -C /srv/wildstone/config rev-parse HEAD)" = "$RESET_COMMIT"
set +e
STATUS_RESULT="$(python3 -m catalog status \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID")"
STATUS_EXIT=$?
set -e
printf '%s\n' "$STATUS_RESULT" | python3 -c 'import json,re,sys; from catalog.schema import validate_canonical_project_path,validate_host_id,validate_project_name,validate_service_id; project,service,state,aggregate_exit,host=sys.argv[1:]; d=json.load(sys.stdin); fields={"catalog","changes","designated_host","desired_configuration_sha256","name","observed_sha256","ownership","relative_path","service_id","state"}; rows=d.get("projects") if type(d) is dict else None; assert type(d) is dict and set(d)=={"schema_version","result","projects"} and type(d["schema_version"]) is int and d["schema_version"]==1 and (d["result"],aggregate_exit) in {("clean","0"),("modified","1")} and type(rows) is list; assert all(type(r) is dict and set(r)==fields for r in rows); assert all(all(type(r[k]) is str for k in ("name","service_id","relative_path","designated_host","state","ownership","desired_configuration_sha256","observed_sha256")) and validate_project_name(r["name"])==r["name"] and validate_service_id(r["service_id"])==r["service_id"] and validate_host_id(r["designated_host"])==r["designated_host"] and validate_canonical_project_path(r["relative_path"],r["name"])==r["relative_path"] and r["designated_host"]==host and r["state"] in {"managed","modified","custom"} and r["ownership"] in {"catalog-project","custom-project"} and type(r["changes"]) is list and all(type(v) is str for v in r["changes"]) and len(r["changes"])==len(set(r["changes"])) and all(len(r[k])==64 and all(c in "0123456789abcdef" for c in r[k]) for k in ("desired_configuration_sha256","observed_sha256")) and r["relative_path"]=="projects/"+r["name"] and not r["changes"] and r["observed_sha256"]==r["desired_configuration_sha256"] and (((r["state"]=="custom") and r["ownership"]=="custom-project" and r["catalog"] is None) or (r["state"] in {"managed","modified"} and r["ownership"]=="catalog-project" and type(r["catalog"]) is dict and set(r["catalog"])=={"id","version","digest"} and type(r["catalog"]["id"]) is str and type(r["catalog"]["version"]) is str and type(r["catalog"]["digest"]) is str and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?",r["catalog"]["id"]) is not None and re.fullmatch(r"[1-9][0-9]{0,9}",r["catalog"]["version"]) is not None and len(r["catalog"]["digest"])==64 and all(c in "0123456789abcdef" for c in r["catalog"]["digest"]))) for r in rows); assert len({r["name"] for r in rows})==len(rows) and len({r["relative_path"] for r in rows})==len(rows) and len({r["service_id"] for r in rows})==len(rows) and ((d["result"]=="modified")==any(r["state"]=="modified" for r in rows)); related=[r for r in rows if r["name"]==project or r["service_id"]==service or r["relative_path"]=="projects/"+project]; assert len(related)==1; r=related[0]; assert r["name"]==project and r["service_id"]==service and r["relative_path"]=="projects/"+project and r["designated_host"]==host and r["state"]==state' "$PROJECT" "$SERVICE_ID" "$RESET_STATE" "$STATUS_EXIT" "$WILDSTONE_HOST_ID"
test -z "$(find "$TRANSACTIONS" -mindepth 1 -maxdepth 1 -print -quit)"
trap - EXIT HUP INT TERM
"${arcane[@]}" up -d --wait --wait-timeout 180 arcane
```

If any step after the stopped-state proof fails or becomes ambiguous, the trap
keeps the root lock held, preserves the journal and private evidence, and keeps
Arcane stopped for stable inspection from a separate root shell. Recovery uses
the same lock and stopped writer fence. The reset API derives mandatory
forbidden roots and application-data roots from current and candidate metadata;
the CLI exposes no option to weaken that set.

## Journal and recovery boundary

The journal uses these exact phases: `prepared`, `candidate-verified`,
`publication-started`, `files-published`, `index-verified`, `commit-attempted`,
`commit-verified`, and `classification-verified`. Each transition is durable.
Success requires the exact expected child commit, clean index/worktree, exact
project tree read-back, authoritative state classification, journal unlink, and
parent-directory fsync.

Recovery runs while holding the same lock and with Arcane stopped:

```bash
python3 -m catalog recover \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID" --project "$PROJECT" \
  --private-root /srv/wildstone/private/catalog-publication-transactions
```

A precommit outcome restores the exact prior Git/index/project namespace,
quarantines partial candidates, and preserves the source without application
mutation. A postcommit outcome finishes exact commit and classification
read-back, preserves the old source, and stops before the separate deployment
approval. If phase, ancestry, bytes, destination, index, or commit outcome is
ambiguous, preserve the journal and all bytes, keep Arcane stopped, and do not
delete, move, or retry anything. Use only stable inspection (`git status`,
`git show --stat`, catalog `status`, descriptor identities, and recorded
digests), then obtain manual recovery review.

## Break-glass and separation

With Arcane, Homarr, identity, and Caddy unavailable, an operator uses SSH and
direct Compose from the canonical path:

```bash
sudo -i
cd /srv/wildstone
docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml config
docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml ps
```

Starting, stopping, or recreating that application is a separate approved live
change. The Caddy public root may be referenced where application TLS requires
it; never copy, mount, publish, or reference the Caddy private key.

The production bundled catalog is catalog version 3 and contains Audiobookshelf
as its first reviewed application. Homarr remains a platform service rather
than a catalog application. Catalog metadata declares each reviewed application
link and visibility policy; the minimal application installer uses supported
authenticated Homarr OpenAPI REST endpoints to create or reuse the exact app and
add its tile without database access or full-board replacement. A durable
receipt makes normal reruns conflict-preserving and idempotent. If an item POST
has an unknown outcome, the installer retains prepared evidence and requires
manual recovery rather than risking a duplicate. Future catalog browsing and
installation UI in issue #390 uses the same supported behavior. Configuration
recovery restores reviewed definitions, ciphertext, evidence, and age custody.
Application-data recovery restores private service payloads under a separate
single-writer procedure and approval.
