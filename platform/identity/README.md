# Identity operations and recovery

This runbook operates the digest-pinned `wildstone-identity` Compose project
without Homarr, Arcane, or shared sign-in. No Homarr or Arcane dependency is
required for operation or recovery. Run commands from a reviewed checkout at
`/srv/wildstone`. This document does not authorize a live deployment.

## Prerequisites and host layout

The identity host state, configuration, and runtime anchors are root-owned.
Directories below are mode `0700`; configuration, the host lock, and projected
secret files are `root:root` mode `0600`. The projector creates private mode
`0700` generation directories beneath `/run/wildstone/secrets` and atomically
selects `current`. The first-Owner CLI safely creates and holds
`/run/wildstone-identity-first-owner.lock` as `root:root` mode `0600`.

```bash
cd /srv/wildstone
sudo install -d -o root -g root -m 0700 /srv/wildstone/platform/identity/lldap
sudo install -d -o root -g root -m 0700 /srv/wildstone/platform/identity/authelia
sudo install -d -o root -g root -m 0700 /srv/wildstone/config/platform/identity
sudo install -d -o root -g root -m 0700 /run/wildstone/secrets
sudo install -o root -g root -m 0600 \
  platform/identity/config/configuration.yml \
  /srv/wildstone/config/platform/identity/configuration.yml
sudo test -e /srv/wildstone/config/platform/identity/compose.env || \
  sudo install -o root -g root -m 0600 /dev/null \
  /srv/wildstone/config/platform/identity/compose.env
sudo stat -c '%U:%G %a %n' \
  /srv/wildstone/platform/identity/lldap \
  /srv/wildstone/platform/identity/authelia \
  /srv/wildstone/config/platform/identity \
  /srv/wildstone/config/platform/identity/configuration.yml \
  /srv/wildstone/config/platform/identity/compose.env \
  /run/wildstone/secrets
```

Populate `compose.env` through `sudoedit` with the data, config, loopback port,
routing network, and projected-secret paths specified later in this runbook. It
contains paths and non-secret settings, never credential values.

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
document contains exactly these nine files:

- `/run/wildstone/secrets/current/identity/lldap-bind-password`
- `/run/wildstone/secrets/current/identity/lldap-jwt-secret`
- `/run/wildstone/secrets/current/identity/lldap-key-seed`
- `/run/wildstone/secrets/current/identity/authelia-session-secret`
- `/run/wildstone/secrets/current/identity/authelia-storage-encryption-key`
- `/run/wildstone/secrets/current/identity/authelia-reset-password-jwt-secret`
- `/run/wildstone/secrets/current/identity/authelia-oidc-hmac-secret`
- `/run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem`
- `/run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest`

The Homarr digest is one-way provider configuration; issue #372 separately owns
the relying party's plaintext client secret. The Owner password is transient TTY
input and is never part of this document.

Prepare the exact version-1 document in an offline private editor, then paste the
complete JSON only to standard input after running the command below. The shell
disables terminal echo while the CLI reads stdin. Do not pass plaintext in an
argument or environment variable, and never print secret values. End input with
Ctrl-D; the trap restores terminal echo on interruption.

```bash
cd /srv/wildstone
restore_tty() { stty echo; }
trap restore_tty EXIT HUP INT TERM
stty -echo
sudo python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets seal identity
restore_tty
trap - EXIT HUP INT TERM
sudo python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets verify
git -C /srv/wildstone/config diff -- secrets/identity.sops.json
git -C /srv/wildstone/config add secrets/identity.sops.json
git -C /srv/wildstone/config commit -m 'ops(identity): update reviewed ciphertext'
sudo python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets project identity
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
  /run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest
do
  sudo test -f "$secret" || exit 1
  sudo test "$(sudo stat -Lc '%U:%G %a' "$secret")" = 'root:root 600' || exit 1
  sudo stat -Lc '%U:%G %a %n' "$secret"
done
```

The host's age identity at `/var/lib/wildstone/custody/age.key` is decryption
authority, not an ordinary configuration file. Keep its offline encrypted escrow
and recovery identity outside the host and local Git boundary. Never commit,
copy into the state archive, or print the age identity.

Configure `/srv/wildstone/config/platform/identity/compose.env` through
`sudoedit` with these non-secret paths:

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
cd /srv/wildstone
read -r reviewed_prior_commit
git -C /srv/wildstone/config cat-file -e "$reviewed_prior_commit^{commit}"
git -C /srv/wildstone/config show --stat --oneline "$reviewed_prior_commit"
git -C /srv/wildstone/config restore --source="$reviewed_prior_commit" -- \
  secrets/identity.sops.json platform/identity/configuration.yml
sudo python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets verify
sudo python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets project identity
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml config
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

Run this only from an interactive host TTY after LLDAP is healthy. The password
prompt reads the human password from that TTY only; the password never appears
in argv, environment, Git, or a file. Fresh creation uses the scrubbed identity
below and reports `created` only after password authentication and final Owner
membership verification.

```bash
cd /srv/wildstone
sudo python3 platform/identity/first_owner.py \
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
sudo python3 platform/identity/first_owner.py \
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

With `/media/offline/recovery-recipient.txt` containing only the public offline
recovery recipient, create the encrypted state archive, clean Git bundle, and
age identity escrow:

```bash
cd /srv/wildstone
umask 077
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml stop authelia lldap
sudo tar --create --numeric-owner --acls --xattrs \
  --directory /srv/wildstone/platform/identity lldap authelia | \
  age --recipients-file /media/offline/recovery-recipient.txt \
  --output /media/offline/identity-state.tar.age
sudo python3 - <<'PY'
from pathlib import Path
from recovery.secret_custody import RecoveryRunner, export_custody, snapshot_repository

runner = RecoveryRunner()
snapshot_repository(
    Path("/srv/wildstone/config"),
    Path("/media/offline/configuration.bundle"),
    runner,
)
recipient = Path("/media/offline/recovery-recipient.txt").read_text(encoding="utf-8").strip()
export_custody(
    Path("/var/lib/wildstone/custody/age.key"),
    recipient,
    Path("/media/offline/deployment-identity.age"),
    runner,
)
PY
```

Verify all three artifacts before restarting services and before any restore or
promotion. These checks list archive paths and validate escrow structure without
printing an identity or secret value:

```bash
age --decrypt --identity /media/offline/recovery.key \
  /media/offline/identity-state.tar.age | tar --list --file -
git bundle verify /media/offline/configuration.bundle
age --decrypt --identity /media/offline/recovery.key \
  /media/offline/deployment-identity.age | \
  python3 -c 'import json,sys; d=json.load(sys.stdin); assert set(d)=={"identity","schema_version"} and d["schema_version"]==1 and isinstance(d["identity"],str) and bool(d["identity"])'
docker compose \
  --env-file /srv/wildstone/config/platform/identity/compose.env \
  -f platform/identity/compose.yaml up -d --wait --wait-timeout 180
```

Store encrypted state, the Git bundle, and escrow under the approved off-host
retention policy. Keep the offline recovery private identity separately. Verify
checksums, decryption, inventory, expected generation, ownership, modes, and
application behavior before restore or promotion. A restore targets an absent or
empty staging destination first. This runbook intentionally provides no restore
command that writes over live or in-place state. Destructive replacement or
fencing requires explicit user approval after staged verification; preserve the
old host and backup until the promoted replacement passes directory and OIDC
checks.

## Break-glass recovery without shared sign-in

Break-glass depends on pre-existing SSH and host authority, not Authelia, Homarr,
Arcane, OIDC, or shared sign-in. SSH to the designated host and inspect the
project directly:

```bash
ssh operator@identity-host.home.arpa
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
ssh -N -L 127.0.0.1:17170:127.0.0.1:17170 \
  operator@identity-host.home.arpa
```

Open `http://127.0.0.1:17170` on that operator client. Both tunnel ends bind
loopback: the tunnel exposes LLDAP only on the operator's localhost, never a LAN
or public interface. The LLDAP UI/API remains available while Authelia is down.
The Owner CLI also uses the same loopback URL and bind-secret file: completed
state is read-only and pending state follows the safe resume/manual-recovery
behavior documented above.

If secret projection is the recovery action, verify ciphertext, project the
complete generation, inspect owner/mode metadata, and deliberately recreate the
consumers. These commands run on the identity host:

```bash
cd /srv/wildstone
sudo python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets verify
sudo python3 -m bootstrap.secret_custody \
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
