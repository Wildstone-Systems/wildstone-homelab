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

## Snapshot contract

`snapshot_repository` refuses staged, modified, deleted, or untracked content.
It writes a mode `0600` Git bundle through a temporary file and atomic rename,
so the artifact represents committed configuration and ciphertext only. Commit
and review intended changes before taking a snapshot.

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

## Tests

Run the recovery unit suite and architecture boundary checker from the
repository root:

```bash
python3 -m unittest discover -s recovery/tests -p 'test_*.py' -v
python3 tools/architecture/check_boundaries.py
```

Fixtures generate deliberately low-entropy fake values at runtime. Tests do not
contain reusable age private identities or captured deployment ciphertext.
