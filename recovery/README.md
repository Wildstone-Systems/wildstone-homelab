# Independent configuration and age recovery

This module creates two separate recovery artifacts and restores them without a
running Wildstone stack or a network secret service:

1. a Git bundle containing the clean, committed configuration repository; and
2. an age-encrypted escrow document containing the deployment age identity.

Keep the bundle and escrow together only if the recovery age identity is held
separately. The escrow is useful only to whoever controls that recovery
identity.

## Requirements

Recovery uses Python's standard library plus these operator-installed commands:

- `git` for bundle creation and cloning;
- `age` and `age-keygen` for escrow encryption/decryption and recipient
  derivation; and
- `sops` to prove that every restored `*.sops.json` document decrypts with the
  restored deployment identity.

No application UI, identity provider, container runtime, or external secret
server is consulted.

## API

```python
from pathlib import Path

from recovery.secret_custody import (
    RecoveryRunner,
    export_custody,
    restore,
    snapshot_repository,
)

runner = RecoveryRunner()

snapshot_repository(
    Path("/srv/wildstone-config"),
    Path("/media/recovery/configuration.bundle"),
    runner,
)

export_custody(
    Path("/var/lib/wildstone-custody/age.key"),
    "age1...recovery-recipient...",
    Path("/media/recovery/deployment-identity.age"),
    runner,
)

restore(
    Path("/media/recovery/configuration.bundle"),
    Path("/media/recovery/deployment-identity.age"),
    Path("/media/offline/recovery.key"),
    Path("/srv/wildstone-recovered"),
    runner,
)
```

Replace the abbreviated recipient with the recipient derived from the offline
recovery identity. Never put either private identity in source control or a
command argument.

## Backup evidence contract

Declarative backup evidence is configuration, not a backup payload. Store one
canonical file per service at
`recovery/evidence/<service_id>.json` in the configuration repository. The file
is compact, sorted-key UTF-8 JSON with one final newline and mode `0600`:

```json
{"backup_artifact_id":"backup-20261204-123456-a1b2c3","configuration_commit":"<full commit object ID>","metadata_sha256":"<lowercase SHA-256>","observed_at":"2026-12-04T12:34:56Z","restore_result":"verified","schema_version":1,"service_id":"svc_0123456789abcdef0123456789abcdef"}
```

`configuration_commit` is a full local commit object ID, never a branch, tag,
abbreviation, or revision expression. `metadata_sha256` is the lowercase SHA-256
of the exact `projects/<project>/project.metadata.json` bytes in that commit.
Validation resolves the service identity to exactly one canonical project at
that commit and validates that metadata, including its complete storage,
backup, and recovery contract, through the current catalog schema. Evidence
cannot repair incomplete project metadata.

`backup_artifact_id` is an opaque identifier for correlation with a separately
held private backup system. It is not a file path, URL, URI, DSN, credential,
secret, payload locator, or data-bearing label. Canonical compound-token checks
reject forbidden semantic roots anywhere inside a token or compact ID, including
payload, archive, database, private-key, projected-plaintext, application-data,
runtime-state, credential, secret, token, volume, socket, raw-data, and
backup-data meanings. Content, bytes, image, dump, export, copy, and store
semantics are refused when combined with backup, data, payload, private, secret,
token, database, volume, or socket context. A plain `backup` prefix followed by
an opaque date, digest, or random suffix remains valid; unrelated tokens such as
`metadata` are not rejected merely for containing the letters `data`. The closed
evidence record may contain only the seven fields shown above. Application data,
database exports, logs, volumes,
sockets, raw backup bytes, Caddy private keys, credentials, and projected
plaintext—including `/run/wildstone/secrets/current`—must never enter this path
or Git.

`restore_result` has only these meanings:

- `verified`: a separate restore exercise verified the private artifact;
- `failed`: that restore exercise completed unsuccessfully; and
- `not-tested`: no restore result has been established.

A record documents an observation; it does not create a backup, perform a
restore, prove retention, or claim application-data recoverability. Create or
update the private backup first, perform the separately authorized restore test
if applicable, then write the identifier-only evidence, validate it with
`validate_backup_evidence`, review and commit it, and take a clean configuration
snapshot. Never silently overwrite an existing evidence record. Dirty, staged,
or untracked evidence and ciphertext make `snapshot_repository` refuse.

The Git bundle recovers reviewed Compose configuration, SOPS ciphertext,
project metadata, and identifier-only evidence. Git checkout cannot represent
mode `0600`; restore reapplies and fsyncs that mode before publishing the
restored repository. Private application backup payloads remain under separate
backup custody and must be restored by their service procedure after
single-writer fencing. Age identity escrow remains separately encrypted to an
independent recovery identity.

This separation preserves management independence: with Arcane, Homarr,
Caddy, shared sign-in, and the application unavailable, an operator can recover
the configuration bundle and age custody over SSH, inspect the evidence, and
use the reviewed project with direct Docker Compose. Application-data recovery
is a separate human-approved operation and is not implied by configuration
bundle success.

## Snapshot contract

`snapshot_repository` refuses staged, modified, deleted, or untracked content.
Before creating any temporary bundle, it scans `HEAD`, every bundled ref, and
all reachable history with replacement objects, grafts, shallow boundaries,
and alternates disabled. Every reachable tree path and blob must be bounded,
canonical configuration: ordinary files only, valid SOPS ciphertext, complete
project metadata, or identifier-only evidence whose exact commit and metadata
digest linkage validates. Symlinks, submodules, unsafe modes, case collisions,
Unicode paths, forbidden case aliases, and normalized component or filename-stem
compounds such as `applicationdata`, `runtimestate`, `backuppayload`,
`projectedplaintext`, `containerdata`, `databaseconfig`, `logarchive`,
`volumestore`, `socketcopy`, and `privatekeyexport` are refused. Exact canonical
project metadata, evidence metadata, SOPS files, and prose under `docs/` remain
allowed; generic `data` substrings are not a denial rule. Application data,
databases, logs, volumes, sockets, runtime state, private keys, projected
plaintext, backup payloads, and plaintext credentials make the snapshot fail
closed without changing an existing output.

The repository, output ancestry, and `.git` directories remain descriptor-bound
through the cleanliness checks, scan, and bundle creation; their identities,
ancestry, and refs are revalidated before publication. Public recovery APIs
accept exact built-in absolute `Path` values only and reject lexical aliases,
control/space characters, and symlink components before path behavior. Bundle
creation, verification, list-heads, scans, and restore commands share one finite
operation deadline, subprocess-count/time budget, and combined stdout/stderr
ceiling; every owned process group is retired on success or failure.

A successful snapshot retains the exact mode `0600` bundle inode, verifies heads,
Git bundle structure, and the embedded pack checksum through that descriptor,
then performs a bounded full digest and identity readback immediately before and
after descriptor-relative publication. An existing output is hard-linked to a
private retained backup until replacement and parent-directory fsync are durable.
Pre-commit failure restores the prior exact inode and bytes. If rollback
durability cannot be classified, recovery refuses with
`repository bundle recovery required` and preserves the prior output plus a
`.snapshot-recovery-candidate-*` bundle for deterministic operator recovery.
Commit and review intended changes before taking a snapshot.

## Escrow contract

`export_custody` reads at most 64 KiB from a regular deployment identity file,
wraps it in the exact JSON schema below, and supplies that JSON to `age` over
standard input:

```json
{"identity":"<deployment identity contents>","schema_version":1}
```

Plaintext escrow is never written to a temporary file. The encrypted output is
written atomically with mode `0600`. Encryption command failures expose only a
fixed operation name, not command stderr or identity material.

## Restore contract

The destination must be absent or an empty directory. Restore decrypts escrow
in memory, accepts only the exact version-1 schema, derives the deployment
recipient, and builds the result in a private sibling staging directory. Before
publishing the result it verifies all of the following:

- the Git bundle clones successfully;
- `.sops.yaml` names exactly the derived deployment recipient;
- every file matching `*.sops.json` names exactly that recipient; and
- every such ciphertext decrypts successfully through `sops`.

A successful destination has this layout:

```text
wildstone-recovered/
├── repository/       # cloned committed configuration and ciphertext
└── custody/          # mode 0700
    └── age.key       # mode 0600
```

The restored identity is written atomically. If decryption, schema validation,
cloning, recipient verification, or ciphertext verification fails, the staging
directory is removed and no partial restored tree is published. Existing
non-empty destinations are never modified.

After a successful restore, move the custody directory to the deployment's
approved identity location if needed, retain its permissions, and run the
normal configuration deployment procedure. Rotate the recovery and deployment
identities if custody may have been exposed.

## Catalog transaction recovery

[`catalog/README.md`](../catalog/README.md) is the canonical operator contract
for unified project custody. Catalog recovery always holds the one root-owned
transaction lock and keeps the Arcane writer stopped. Arcane's read-only
canonical project bind and absent repository bind limit direct declared bind
authority only. Its writable rootful Docker socket can mount, read, or write any
host path and is not a containment or security boundary. Operator trust,
stopping Arcane, and verifying it stopped are required before custody, reset, or
recovery. SSH and direct Compose recovery remain independent.

**Precommit recovery** restores the exact prior HEAD, index, and canonical
project namespace; moves any partial candidate into private quarantine; must
preserve the source; and performs no application mutation. It does not start,
stop, deploy, restart, or alter an application's data.

**Postcommit recovery** proves the exact expected child commit and tree, must
finish classification and exact commit read-back, preserve the old source in
private custody, and stop before the separate deployment approval. A committed
configuration is not authorization to change a running application.

**Ambiguous recovery** is fail closed. Preserve the journal and all bytes, keep
Arcane stopped, and do not delete, move, or retry any source, destination,
quarantine, or transaction path. Stable inspection is limited to recorded
object identities and digests, `git status`, `git show --stat`, and
`python3 -m catalog status`; obtain manual review before another mutation.

Configuration recovery and application-data recovery are separate. Git excludes
application data, databases, logs, volumes, sockets, raw backup payloads, and
runtime plaintext. Backup evidence contains identifiers, digests, and status only.
The configuration bundle contains reviewed definitions, project metadata,
SOPS ciphertext, and identifier-only evidence; application backup payloads stay
under private service custody. Deployment age custody is encrypted to an
independent age custody identity and is restored independently from both the
configuration bundle and application data. Single-writer service procedures and
separate approval govern application-data recovery.

Break-glass configuration inspection works over SSH and direct Compose from
`/srv/wildstone/config/projects/<project>` while Arcane, Homarr, identity, and
Caddy are unavailable. Caddy's public root certificate may be recovered with
configuration; its private key never enters Git, evidence, or a project bundle.
None of these procedures authorizes a live deployment.

## Tests

Run the recovery unit suite and architecture boundary checker from the
repository root:

```bash
python3 -m unittest discover -s recovery/tests -p 'test_*.py' -v
python3 tools/architecture/check_boundaries.py
```

Fixtures generate deliberately low-entropy fake values at runtime. Tests do not
contain reusable age private identities or captured deployment ciphertext.
