# Identity operations and recovery

This runbook operates the digest-pinned `wildstone-identity` Compose project
without Homarr, Arcane, or shared sign-in. No Homarr or Arcane dependency is
required for operation or recovery. Run commands from a reviewed checkout at
`/srv/wildstone`. This document does not authorize a live deployment.

## Audited root-operator boundary and host layout

Open one explicit audited root-operator session before any operational command:

```bash
sudo -i
cd /srv/wildstone
```

All operational Git, Compose, backup, and recovery commands below run inside
this same root shell from `/srv/wildstone`. Do not mix an unprivileged checkout
with root-owned configuration. Exit the root shell when the procedure is done.
This boundary makes every shown command able to read the root-owned mode-`0700`
directories and mode-`0600` files it uses.

The identity host state, configuration, and runtime anchors are root-owned.
Directories below are mode `0700`; configuration, the host lock, and projected
secret files are `root:root` mode `0600`. The projector creates private mode
`0700` generation directories beneath `/run/wildstone/secrets` and atomically
selects `current`. The first-Owner CLI safely creates and holds
`/run/wildstone-identity-first-owner.lock` as `root:root` mode `0600`.

```bash
install -d -o root -g root -m 0700 /srv/wildstone/platform/identity/lldap
install -d -o root -g root -m 0700 /srv/wildstone/platform/identity/authelia
install -d -o root -g root -m 0700 /srv/wildstone/config/platform/identity
install -d -o root -g root -m 0700 /run/wildstone/secrets
install -o root -g root -m 0600 \
  platform/identity/config/configuration.yml \
  /srv/wildstone/config/platform/identity/configuration.yml
test -e /srv/wildstone/config/platform/identity/compose.env || \
  install -o root -g root -m 0600 /dev/null \
  /srv/wildstone/config/platform/identity/compose.env
stat -c '%U:%G %a %n' \
  /srv/wildstone/platform/identity/lldap \
  /srv/wildstone/platform/identity/authelia \
  /srv/wildstone/config/platform/identity \
  /srv/wildstone/config/platform/identity/configuration.yml \
  /srv/wildstone/config/platform/identity/compose.env \
  /run/wildstone/secrets
```

Populate `compose.env` in this root shell with a private editor. It contains
paths and non-secret settings, never credential values.

Create the external routing network once, using Caddy's established convention:

```bash
docker network inspect wildstone-routing >/dev/null 2>&1 || \
  docker network create wildstone-routing
```

Production publishes only the LLDAP administrative HTTP listener at
`127.0.0.1:17170`; LDAP itself is not host-published. **LLDAP has no public route.**
It also has no Caddy route. Authelia alone joins `wildstone-routing` as
`wildstone-auth`; issue #377 owns installation of the reviewed Caddy route.

## Secret custody and projection

Use only the repository's `bootstrap.secret_custody` interface. The `identity`
document contains exactly these twelve files:

- `/run/wildstone/secrets/current/identity/lldap-bind-password`
- `/run/wildstone/secrets/current/identity/lldap-jwt-secret`
- `/run/wildstone/secrets/current/identity/lldap-key-seed`
- `/run/wildstone/secrets/current/identity/authelia-session-secret`
- `/run/wildstone/secrets/current/identity/authelia-storage-encryption-key`
- `/run/wildstone/secrets/current/identity/authelia-reset-password-jwt-secret`
- `/run/wildstone/secrets/current/identity/authelia-oidc-hmac-secret`
- `/run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem`
- `/run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest`
- `/run/wildstone/secrets/current/identity/homarr-oidc-client-secret`
- `/run/wildstone/secrets/current/identity/homarr-auth-secret`
- `/run/wildstone/secrets/current/identity/homarr-encryption-key`

The Homarr digest is one-way provider configuration consumed by identity. Homarr
owns and alone mounts the matching plaintext client secret plus its stable auth
and encryption secrets. They share this document only because projection replaces
`current` atomically: reseal and project one complete identity generation and
must not seal or project a partial Homarr-only identity document. The Owner
password is transient TTY input and is never part of this document.

The accepted v1 shape is exactly
`{"schema_version":1,"files":[{"path":"identity/<artifact>","content":"<nonempty private value>"}]}`:
only `schema_version` and `files` exist at the top level, and every file object
has only `path` and `content`. The following executable producer opens separate
non-seeking read and write handles on the controlling `/dev/tty`, prompts
privately with echo disabled by `getpass`,
rejects any empty value, and emits JSON only to the custody command's stdin.
Plaintext is never placed in argv, environment, a disk file, or logs. Never print secret values.

```bash
# identity-secret-producer
python3 - <<'PY' | python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets seal identity
import getpass
import json
import re
import sys
import termios

ARTIFACTS = (
    "identity/lldap-bind-password",
    "identity/lldap-jwt-secret",
    "identity/lldap-key-seed",
    "identity/authelia-session-secret",
    "identity/authelia-storage-encryption-key",
    "identity/authelia-reset-password-jwt-secret",
    "identity/authelia-oidc-hmac-secret",
    "identity/authelia-oidc-jwks.pem",
    "identity/homarr-oidc-client-secret-digest",
    "identity/homarr-oidc-client-secret",
    "identity/homarr-auth-secret",
    "identity/homarr-encryption-key",
)
JWKS_PATH = "identity/authelia-oidc-jwks.pem"
PEM_BEGIN = "-----BEGIN PRIVATE KEY-----"
PEM_END = "-----END PRIVATE KEY-----"
MAX_PEM_BYTES = 16 * 1024
MAX_PEM_LINES = 256
MAX_PEM_LINE_BYTES = 128
PEM_BODY = re.compile(
    r"(?:(?:[A-Za-z0-9+/]{4}){1,32}|"
    r"(?:[A-Za-z0-9+/]{4}){0,31}(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=))"
)


def read_private_key(tty_input, tty_output):
    original = termios.tcgetattr(tty_input.fileno())
    private = original.copy()
    private[3] &= ~termios.ECHO
    print(f"{JWKS_PATH} (paste PEM):", file=tty_output, flush=True)
    termios.tcsetattr(tty_input.fileno(), termios.TCSAFLUSH, private)
    try:
        lines = []
        total_bytes = 0
        for line_number in range(MAX_PEM_LINES):
            line = tty_input.readline(MAX_PEM_LINE_BYTES + 2)
            if not line or not line.endswith("\n"):
                raise ValueError("private key must end each line with a newline")
            try:
                line_bytes = len(line.encode("ascii"))
            except UnicodeEncodeError as error:
                raise ValueError("private key must be ASCII") from error
            total_bytes += line_bytes
            if total_bytes > MAX_PEM_BYTES or line_bytes > MAX_PEM_LINE_BYTES + 1:
                raise ValueError("private key exceeds conservative bounds")
            value = line[:-1]
            if line_number == 0:
                if value != PEM_BEGIN:
                    raise ValueError("private key has an invalid begin marker")
            elif value == PEM_END:
                if len(lines) < 2:
                    raise ValueError("private key needs a nonempty body")
                lines.append(line)
                return "".join(lines)
            elif not PEM_BODY.fullmatch(value):
                raise ValueError("private key body is invalid")
            lines.append(line)
        raise ValueError("private key exceeds the line limit")
    finally:
        termios.tcsetattr(tty_input.fileno(), termios.TCSAFLUSH, original)
        print(file=tty_output, flush=True)


files = []
with (
    open("/dev/tty", "r", encoding="utf-8", newline="\n") as tty_input,
    open("/dev/tty", "w", encoding="utf-8", newline="\n", buffering=1) as tty_output,
):
    for path in ARTIFACTS:
        if path == JWKS_PATH:
            value = read_private_key(tty_input, tty_output)
        else:
            value = getpass.getpass(f"{path}: ", stream=tty_output)
        if not value:
            print("all twelve identity artifacts must be nonempty", file=sys.stderr)
            raise SystemExit(1)
        files.append({"path": path, "content": value})
json.dump({"schema_version": 1, "files": files}, sys.stdout, separators=(",", ":"))
PY
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets verify
```

Review only the ciphertext diff, recipient metadata, fixed artifact names, and
CLI result. Do not decrypt into a review file. Confirm every projected artifact
is a root-owned, mode-`0600` regular file without reading its contents:

```bash
for secret in \
  /run/wildstone/secrets/current/identity/lldap-bind-password \
  /run/wildstone/secrets/current/identity/lldap-jwt-secret \
  /run/wildstone/secrets/current/identity/lldap-key-seed \
  /run/wildstone/secrets/current/identity/authelia-session-secret \
  /run/wildstone/secrets/current/identity/authelia-storage-encryption-key \
  /run/wildstone/secrets/current/identity/authelia-reset-password-jwt-secret \
  /run/wildstone/secrets/current/identity/authelia-oidc-hmac-secret \
  /run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem \
  /run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest \
  /run/wildstone/secrets/current/identity/homarr-oidc-client-secret \
  /run/wildstone/secrets/current/identity/homarr-auth-secret \
  /run/wildstone/secrets/current/identity/homarr-encryption-key
do
  test -f "$secret" || exit 1
  test "$(stat -Lc '%U:%G %a' "$secret")" = 'root:root 600' || exit 1
  stat -Lc '%U:%G %a %n' "$secret"
done
```

The host's age identity at `/var/lib/wildstone/custody/age.key` is decryption
authority, not an ordinary configuration file. Keep its offline encrypted escrow
and recovery identity outside the host and local Git boundary. Never commit,
copy into the state archive, or print the age identity.

Configure `/srv/wildstone/config/platform/identity/compose.env` with a private
editor in the audited root shell, using these non-secret paths:

```dotenv
LLDAP_DATA_PATH=/srv/wildstone/platform/identity/lldap
AUTHELIA_DATA_PATH=/srv/wildstone/platform/identity/authelia
AUTHELIA_CONFIG_PATH=/srv/wildstone/config/platform/identity
LLDAP_LOOPBACK_HTTP_PORT=17170
WILDSTONE_ROUTING_NETWORK=wildstone-routing
LLDAP_JWT_SECRET_FILE=/run/wildstone/secrets/current/identity/lldap-jwt-secret
LLDAP_KEY_SEED_FILE=/run/wildstone/secrets/current/identity/lldap-key-seed
LLDAP_BIND_PASSWORD_FILE=/run/wildstone/secrets/current/identity/lldap-bind-password
AUTHELIA_SESSION_SECRET_FILE=/run/wildstone/secrets/current/identity/authelia-session-secret
AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE=/run/wildstone/secrets/current/identity/authelia-storage-encryption-key
AUTHELIA_RESET_PASSWORD_JWT_SECRET_FILE=/run/wildstone/secrets/current/identity/authelia-reset-password-jwt-secret
AUTHELIA_OIDC_HMAC_SECRET_FILE=/run/wildstone/secrets/current/identity/authelia-oidc-hmac-secret
AUTHELIA_OIDC_JWKS_FILE=/run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem
HOMARR_OIDC_CLIENT_SECRET_DIGEST_FILE=/run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest
```

### Commit the complete local configuration generation

`/srv/wildstone` is the product checkout. `/srv/wildstone/config` is the
root-owned local configuration Git repository. Review and commit the
configuration, environment path contract, and ciphertext as one generation:

```bash
git -C /srv/wildstone/config diff -- \
  platform/identity/configuration.yml \
  platform/identity/compose.env \
  secrets/identity.sops.json
git -C /srv/wildstone/config add -- \
  platform/identity/configuration.yml \
  platform/identity/compose.env \
  secrets/identity.sops.json
git -C /srv/wildstone/config diff --cached
git -C /srv/wildstone/config commit -m 'ops(identity): update reviewed identity generation'
test -z "$(git -C /srv/wildstone/config status --porcelain)"
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets project identity
```

The empty porcelain status is mandatory before backup.

## Validate, start, and inspect

Render before changing containers, then run repository architecture, Compose, and
scrubbed route/alias contracts. The route fixture is validation evidence only.
Issue #377 installs the production route; do not make ad hoc production route
edits or Caddy reloads for this identity issue.

```bash
cd /srv/wildstone
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml config
python3 tools/architecture/check_boundaries.py
python3 tools/architecture/check_compose.py
python3 platform/caddy/routes.py validate \
  --routes platform/identity/routes.fixture.json
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml pull
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml up -d --wait --wait-timeout 180
python3 platform/caddy/routes.py check-aliases \
  --routes platform/identity/routes.fixture.json \
  --network wildstone-routing
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml ps
```

`up --wait --wait-timeout 180` bounds startup health inspection and fails if the
services do not become healthy. Use `ps` for routine status. Logs can contain
server-supplied text and, during failures, credential-adjacent details; do not
publish, redirect, or attach them. Only when needed, inspect a short bounded
window in the operator's private terminal and never paste secret values:

```bash
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml logs --since 10m --tail 200 authelia lldap
```

After any successful secret projection, recreate both consuming services and
repeat bounded health, route-alias, and OIDC verification. A restart does not
reload Compose file secrets.

```bash
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml up -d --force-recreate lldap authelia
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml up -d --wait --wait-timeout 180
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml ps
```

### Safe rollback

Rollback means selecting a human-reviewed prior local-Git commit containing the
ciphertext and configuration, verifying it, projecting it, and deliberately
recreating consumers. Inspect the commit before entering its identifier on
standard input. The persistent data directories remain unchanged and preserved;
rollback does not replace LLDAP or Authelia state.

```bash
# identity-rollback-script
set -Eeuo pipefail
test -z "$(git -C /srv/wildstone/config status --porcelain)"
read -r raw_reviewed_prior_commit
reviewed_prior_commit="$(git -C /srv/wildstone/config rev-parse \
  --verify --end-of-options "${raw_reviewed_prior_commit}^{commit}")"
git -C /srv/wildstone/config show --stat --oneline \
  --end-of-options "$reviewed_prior_commit"
for required_path in \
  platform/identity/configuration.yml \
  platform/identity/compose.env \
  secrets/identity.sops.json
do
  git -C /srv/wildstone/config cat-file -e -- \
    "$reviewed_prior_commit:$required_path"
done
git -C /srv/wildstone/config restore --source="$reviewed_prior_commit" -- \
  platform/identity/configuration.yml \
  platform/identity/compose.env \
  secrets/identity.sops.json
git -C /srv/wildstone/config diff --quiet --end-of-options \
  "$reviewed_prior_commit" -- \
  platform/identity/configuration.yml \
  platform/identity/compose.env \
  secrets/identity.sops.json
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets verify
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml config
git -C /srv/wildstone/config add -- \
  platform/identity/configuration.yml \
  platform/identity/compose.env \
  secrets/identity.sops.json
git -C /srv/wildstone/config diff --cached --quiet --exit-code && \
  { printf 'selected rollback is already current; no rollback commit created\n' >&2; exit 1; }
git -C /srv/wildstone/config commit \
  -m "ops(identity): rollback to reviewed source $reviewed_prior_commit"
test -z "$(git -C /srv/wildstone/config status --porcelain)"
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets project identity
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml up -d --force-recreate lldap authelia
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml up -d --wait --wait-timeout 180
```

Retain both the previous reviewed ciphertext commit and the new commit until
health and a clean authorization-code flow have passed. If either fails, leave
persistent data in place and escalate for reviewed recovery.

## First household Owner

Docker Engine 29 may suppress host publication when LLDAP is attached only to
its internal bridge, even though Compose declares `127.0.0.1:17170`. The
foundation setup's private first-Owner adapter handles this case without
changing Compose or exposing another listener: host root verifies the canonical
LLDAP container and its sole internal identity bridge, pins its inspected IPv4
endpoint and port 17170, and rechecks that binding before each bounded request.
Only the login and GraphQL POSTs are accepted; proxy environment and redirects
are not used. Ambiguous endpoints fail closed. No container address is accepted
as configuration, and the standalone CLI's literal-loopback validation remains
unchanged. This is a bootstrap transport, **not** proof that an operator's SSH
tunnel or the loopback administration UI works on that Engine version. Do not
attach LLDAP to routing or add a Caddy route to work around missing publication.

Run this only from an interactive host TTY after LLDAP is healthy. The password
reader must open `/dev/tty`; there is no stdin fallback, and inability to open or
read that TTY fails closed with a redacted error. Echo is disabled only for the
bounded password read and restored even on interruption. The password never
appears in argv, environment, Git, or a file. Fresh creation uses the scrubbed
identity below and reports `created` only after password authentication and final
Owner membership verification. Direct function injection used by unit and smoke
tests remains independent of the CLI TTY reader.

```bash
python3 platform/identity/first_owner.py \
  --base-url http://127.0.0.1:17170 \
  --bind-secret-file /run/wildstone/secrets/current/identity/lldap-bind-password \
  --username owner \
  --email owner@wildstone.invalid \
  --display-name 'Household Owner'
```

An exact idempotent rerun uses the identical command. It reports
`already-present`, performs no mutation, and returns before asking for the Owner
password:

```bash
python3 platform/identity/first_owner.py \
  --base-url http://127.0.0.1:17170 \
  --bind-secret-file /run/wildstone/secrets/current/identity/lldap-bind-password \
  --username owner \
  --email owner@wildstone.invalid \
  --display-name 'Household Owner'
```

A same-username/different-email, same-email/different-username, existing unmarked
identity, foreign Owner, or ambiguous inventory is a conflict refusal before
mutation. Do not change the requested identity to work around that refusal.

The root-owned `/run/wildstone-identity-first-owner.lock` serializes the complete
transition. `wildstone_bootstrap_pending` and the deterministic reservation group
mark an interrupted operation. An exact rerun may report `resumed`; ambiguous or
changed state reports that manual recovery is required. **No automatic user deletion**
occurs, and there is no plaintext resumable password state. The CLI
re-prompts through the TTY when a safe pending transition needs the password.
Never manually remove markers or grant membership without separately reviewed
recovery and a complete inventory check.

## Encrypted backup boundary

The persistent application boundary is the complete
`/srv/wildstone/platform/identity/lldap` tree (including
`/srv/wildstone/platform/identity/lldap/users.db` and LLDAP's relevant state)
and the complete `/srv/wildstone/platform/identity/authelia` tree (including
`/srv/wildstone/platform/identity/authelia/db.sqlite3`, notifications, and other
Authelia storage). Stop both writers to quiesce SQLite before the archive; a
separately qualified database-consistent snapshot method may replace the stop.
The tar metadata preserves numeric ownership, ACLs, extended attributes, and
modes so a staged restore can preserve owner and mode exactly.

The other two boundaries are the clean reviewed local Git repository at
`/srv/wildstone/config`, whose `secrets/identity.sops.json` is already SOPS
ciphertext, and offline encrypted escrow of
`/var/lib/wildstone/custody/age.key`. Never include
`/run/wildstone/secrets` in a backup or ordinary archive: projected plaintext is
regenerated from reviewed ciphertext.

With `/media/offline/recovery-recipient.txt` containing one public offline
recovery recipient, run this root-owned executable script. Every preflight occurs
before writers stop. The EXIT trap always starts both writers and performs
bounded health; if backup and restart both fail, it reports both and returns the
original backup failure. A failed private temporary generation is retained for
review rather than broadly deleted.

```bash
# identity-backup-script
set -Eeuo pipefail
umask 077
compose=(docker compose --env-file /srv/wildstone/config/platform/identity/compose.env -f platform/identity/compose.yaml)
backup_root=/media/offline/identity-backups
generation="$(date -u +%Y%m%dT%H%M%SZ)"
final_generation="$backup_root/$generation"

# Preflight: clean config, public recipient, tools, writable off-host mount, absent final.
test -z "$(git -C /srv/wildstone/config status --porcelain)"
for tool in age git tar python3 mountpoint mktemp; do command -v "$tool" >/dev/null; done
mountpoint -q /media/offline
install -d -o root -g root -m 0700 "$backup_root"
test -w "$backup_root"
test ! -e "$final_generation"
recipient="$(cat /media/offline/recovery-recipient.txt)"
printf '%s\n' "$recipient" | grep -Eq '^age1[0-9a-z]{8,4096}$'
test "$(wc -l < /media/offline/recovery-recipient.txt)" -eq 1
temporary_generation="$(mktemp --directory "$backup_root/.identity-generation.XXXXXXXX")"
chmod 0700 "$temporary_generation"

restart_writers() {
  backup_status=$?
  trap - EXIT
  set +e
  "${compose[@]}" up -d authelia lldap
  start_status=$?
  "${compose[@]}" up -d --wait --wait-timeout 180 authelia lldap
  health_status=$?
  if (( backup_status != 0 )); then
    printf 'identity backup failed; private generation retained: %s\n' \
      "$temporary_generation" >&2
  fi
  if (( start_status != 0 || health_status != 0 )); then
    printf 'identity writer restart or bounded health failed\n' >&2
  fi
  if (( backup_status != 0 )); then
    exit "$backup_status"
  fi
  if (( start_status != 0 || health_status != 0 )); then
    exit 1
  fi
  exit 0
}
trap restart_writers EXIT

"${compose[@]}" stop authelia lldap
tar --create --numeric-owner --acls --xattrs \
  --directory /srv/wildstone/platform/identity lldap authelia | \
  age --recipients-file /media/offline/recovery-recipient.txt \
    --output "$temporary_generation/identity-state.tar.age"
python3 - "$temporary_generation" "$recipient" <<'PY'
from pathlib import Path
import sys
from recovery.secret_custody import RecoveryRunner, export_custody, snapshot_repository

generation = Path(sys.argv[1])
recipient = sys.argv[2]
runner = RecoveryRunner()
snapshot_repository(
    Path("/srv/wildstone/config"), generation / "configuration.bundle", runner
)
export_custody(
    Path("/var/lib/wildstone/custody/age.key"),
    recipient,
    generation / "deployment-identity.age",
    runner,
)
PY
age --decrypt --identity /media/offline/recovery.key \
  "$temporary_generation/identity-state.tar.age" | tar --list --file - >/dev/null
git bundle verify "$temporary_generation/configuration.bundle" >/dev/null
age --decrypt --identity /media/offline/recovery.key \
  "$temporary_generation/deployment-identity.age" | \
  python3 -c 'import json,sys; d=json.load(sys.stdin); assert set(d)=={"identity","schema_version"} and d["schema_version"]==1 and isinstance(d["identity"],str) and bool(d["identity"])'
test "$(find "$temporary_generation" -mindepth 1 -maxdepth 1 -type f | wc -l)" -eq 3
mv -- "$temporary_generation" "$final_generation"
```

The encrypted generation contains `/media/offline/identity-state.tar.age`,
`/media/offline/configuration.bundle`, and
`/media/offline/deployment-identity.age` as the three conceptual artifacts;
the actual published files are together under the generation directory. No live
projected plaintext is backed up. Verify all three before restore or promotion.

## Non-destructive staged restore

The real safe recovery API is
`restore(snapshot, custody_export, recovery_identity, destination, runner)`.
It accepts only an absent or empty destination, clones the Git bundle, restores
the encrypted custody artifact, derives its recipient, and verifies every SOPS
ciphertext before atomically publishing the staging destination.

Select a reviewed published generation, validate it as one canonical direct child of
the trusted backup root, then restore configuration, custody, and state only into
separate staging roots. The exact UTC basename rule rejects slashes, absolute
paths, dots, and traversal before any artifact is read; a symlink generation is
also rejected:

```bash
# identity-staged-restore-script
set -Eeuo pipefail
backup_root=/media/offline/identity-backups
read -r reviewed_generation
[[ "$reviewed_generation" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]
candidate_generation="$backup_root/$reviewed_generation"
test ! -L "$candidate_generation"
test -d "$candidate_generation"
canonical_backup_root="$(realpath -e -- "$backup_root")"
canonical_generation="$(realpath -e -- "$candidate_generation")"
test "$(dirname -- "$canonical_generation")" = "$canonical_backup_root"
test "$(basename -- "$canonical_generation")" = "$reviewed_generation"
install -d -o root -g root -m 0700 /srv/wildstone-recovery
test ! -e /srv/wildstone-recovery/staged-config || \
  test -z "$(find /srv/wildstone-recovery/staged-config -mindepth 1 -maxdepth 1 -print -quit)"
python3 - "$canonical_generation" <<'PY'
from pathlib import Path
import sys
from recovery.secret_custody import RecoveryRunner, restore

generation = Path(sys.argv[1])
restore(
    generation / "configuration.bundle",
    generation / "deployment-identity.age",
    Path("/media/offline/recovery.key"),
    Path("/srv/wildstone-recovery/staged-config"),
    RecoveryRunner(),
)
PY
test ! -e /srv/wildstone-recovery/staged-state || \
  test -z "$(find /srv/wildstone-recovery/staged-state -mindepth 1 -maxdepth 1 -print -quit)"
install -d -o root -g root -m 0700 /srv/wildstone-recovery/staged-state
age --decrypt --identity /media/offline/recovery.key \
  "$canonical_generation/identity-state.tar.age" | \
  tar --extract --numeric-owner --same-owner --acls --xattrs \
    --directory /srv/wildstone-recovery/staged-state
```

Validate structure, nonempty databases, Git cleanliness and ciphertext, metadata,
and an expected projected generation without printing any secret:

```bash
test -d /srv/wildstone-recovery/staged-state/lldap
test -s /srv/wildstone-recovery/staged-state/lldap/users.db
test -d /srv/wildstone-recovery/staged-state/authelia
test -s /srv/wildstone-recovery/staged-state/authelia/db.sqlite3
test -z "$(git -C /srv/wildstone-recovery/staged-config/repository status --porcelain)"
python3 - <<'PY'
import json
from pathlib import Path
path = Path("/srv/wildstone-recovery/staged-config/repository/secrets/identity.sops.json")
document = json.loads(path.read_text(encoding="utf-8"))
assert isinstance(document.get("sops", {}).get("age"), list)
assert document["sops"]["age"]
PY
stat -c '%u:%g %a %n' \
  /srv/wildstone-recovery/staged-state/lldap \
  /srv/wildstone-recovery/staged-state/lldap/users.db \
  /srv/wildstone-recovery/staged-state/authelia \
  /srv/wildstone-recovery/staged-state/authelia/db.sqlite3 \
  /srv/wildstone-recovery/staged-config/custody/age.key
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone-recovery/staged-config/repository \
  --identity /srv/wildstone-recovery/staged-config/custody/age.key \
  --runtime /srv/wildstone-recovery/staged-secrets verify
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone-recovery/staged-config/repository \
  --identity /srv/wildstone-recovery/staged-config/custody/age.key \
  --runtime /srv/wildstone-recovery/staged-secrets project identity
test "$(find /srv/wildstone-recovery/staged-secrets/current/identity \
  -maxdepth 1 -type f | wc -l)" -eq 12
```

Stop here. There is no restore command that writes over live or in-place state,
and no command in this runbook that promotes, replaces, or fences live state.
Destructive replacement or fencing requires explicit user approval after this
staged evidence is reviewed. Preserve the old host and published encrypted
generation until any separately approved recovery passes full directory and OIDC
checks.

## Break-glass recovery without shared sign-in

Break-glass depends on pre-existing SSH and host authority, not Authelia, Homarr,
Arcane, OIDC, or shared sign-in. From the unprivileged operator client, open SSH.
Immediately inside that remote session, enter the audited root shell and change
to the product checkout before any Compose or custody command:

```bash
# identity-break-glass-remote
# Client command; the following lines run in the resulting remote session.
ssh operator@identity-host.home.arpa
sudo -i
cd /srv/wildstone
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml ps
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml stop authelia
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml ps
```

Stopped or failed Authelia does not prevent host-loopback LLDAP administration.
From a separate operator client terminal, create this exact SSH tunnel:

```bash
# identity-break-glass-client-tunnel
ssh -N -L 127.0.0.1:17170:127.0.0.1:17170 \
  operator@identity-host.home.arpa
```

Open `http://127.0.0.1:17170` on that operator client. Both tunnel ends bind
loopback: the tunnel exposes LLDAP only on the operator's localhost, never a LAN
or public interface. The LLDAP UI/API remains available while Authelia is down.
The Owner CLI also uses the same loopback URL and bind-secret file: completed
state is read-only and pending state follows the safe resume/manual-recovery
behavior documented above.

If secret projection is the recovery action, return to the still-open audited
root shell in the remote SSH session. Verify ciphertext, project the complete
generation, inspect owner/mode metadata, and deliberately recreate the
consumers. Every command in this block runs remotely in that root shell; none
runs after exiting SSH:

```bash
cd /srv/wildstone
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets verify
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets project identity
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml up -d --force-recreate lldap authelia
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml up -d --wait --wait-timeout 180
```

## Authority separation

The household Owner grants only household OIDC group and application access. It
does **not** grant root, SSH, Docker, Caddy, Arcane administrator,
`infrastructure-admin`, backup, age-key, secret-custody, or host authority.
Arcane is a separate future issue and future client and must remain absent from
this identity project. Break-glass relies on SSH and host authority; it is
independent of, and does not rely on, shared sign-in or OIDC.
