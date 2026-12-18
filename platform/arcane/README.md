# Arcane operations, ownership, and recovery

This runbook operates the digest-pinned `wildstone-arcane` project. It does not
authorize or perform a live deployment. Every production execution requires a
separately approved host change.

## Authority boundary

Arcane is a trusted Docker administrator. Arcane administration, access to the
direct Docker socket, and root on the host are **host-root equivalent** authority
classes. The socket bind is not read-only API access. A socket proxy that still
allows container creation, exec, and host mounts is not a privilege boundary;
it would add an availability dependency without containing this full
administrator. Caddy supplies private transport, not privilege reduction, and
remains the only HTTP publisher. Arcane has no host port.

The `wildstone-operator` account is a separate local administrator, independent
of every household Owner or LLDAP password. Local authentication stays enabled
and OIDC stays disabled. A household Owner does not receive Arcane or any other
infrastructure authority. `ARCANE_AUTO_UPDATE=false`; image upgrades are
reviewed digest changes. Do not configure Arcane Git Sync, Git credentials, or
managed-project write-back.

`ARCANE_TRUSTED_PROXIES` must be the exact Caddy address as `/32` or the exact
shared routing subnet obtained with `docker network inspect`; broad private
ranges are forbidden. The production `compose.env` records that reviewed CIDR.

## Foundation runtime identity and private secrets

The guided foundation sets Arcane `PUID=0` and `PGID=0`, independently of
Caddy's non-root UID/GID and the selected durable-directory owner. This is an
explicit supported Arcane runtime, not a sandbox: its direct rootful Docker
socket already confers host-root-equivalent authority. The canonical Compose
file is unchanged; the generated project `.env` selects this policy.

The pinned image starts `./arcane` as root. Upstream revision
`e48ad82dc0ff0531e909bf86006a251b4112b416`,
`backend/pkg/startup/runtime_identity.go`, accepts numeric zero for both IDs
and skips re-exec when that identity is already active. A non-root selection
re-execs the binary, which loads configuration and `_FILE` secrets again.
There is no secret-owner projection hook in this runtime-identity path.
Compose local file secrets preserve host ownership; specifying secret UID/GID
cannot make root-owned mode-`0600` bind sources readable by a different UID.

Keep all fourteen foundation secrets root-owned mode `0600`; do not chmod them
world-readable, add a broad root group, duplicate credentials, or regenerate
the encryption key. Boot projection and verification retain the same private
custody contract. Existing Arcane data directories keep their approved owner;
the root runtime can use existing SQLite files without a data move or reset.
Caddy's runtime identity and state ownership must not change to fix Arcane.

Existing installations are deliberately **not** silently rewritten. A changed
`.env` remains a configuration conflict until the operator approves an exact
diff, saves a private backup outside configuration Git, and reconciles only
that file. Recreate only Arcane from its canonical project (a stopped container
still holds the old environment; `--no-recreate` cannot update it), then read
back health and separately verify `/api/auth/login` plus administrator
`/api/auth/me`. Never reset an existing administrator merely to pass a probe.

## Audited root shell and host layout

Enter one audited root shell and run all following Git, custody, Compose,
backup, and recovery commands from `/srv/wildstone`:

```bash
sudo -i
cd /srv/wildstone
install -d -o root -g root -m 0700 /srv/wildstone/platform/arcane/data
install -d -o root -g root -m 0700 /srv/wildstone/config/projects
install -d -o root -g root -m 0700 /srv/wildstone/config/platform/arcane
install -d -o root -g root -m 0700 /run/wildstone/secrets
test -e /srv/wildstone/config/platform/arcane/compose.env || install -o root -g root -m 0600 /dev/null /srv/wildstone/config/platform/arcane/compose.env
docker network inspect wildstone-routing >/dev/null 2>&1 || docker network create wildstone-routing
docker network inspect wildstone-routing
```

Create `compose.env` with a private editor. It contains only paths, PUID/PGID,
the routing-network name, and the exact trusted-proxy CIDR. It never contains a
password or encryption key. Mount `/srv/wildstone/config/projects` read-only.
The absence of a repository or `.git` bind withholds direct declared bind
authority only; the rootful Docker socket can bypass it.

## SOPS/age projection and first local administrator

The host-local configuration repository stores `secrets/arcane.sops.json`.
Its closed v1 plaintext document has exactly `arcane/encryption-key`. The encryption key is stable custody material
for `/app/data`; losing or changing it can make encrypted Arcane state
unreadable. The native initial password is application state, not a projected secret.

This standalone producer reads the encryption key from the private controlling terminal and sends
the JSON document only over standard input. Nothing prints a secret or places
one in argv, environment, shell history, or a plaintext file:

```bash
# arcane-secret-producer
python3 - <<'PY' | python3 -m bootstrap.secret_custody --repo /srv/wildstone/config --identity /var/lib/wildstone/custody/age.key --runtime /run/wildstone/secrets seal arcane
import getpass
import json
import sys

paths = ("arcane/encryption-key",)
files = []
for path in paths:
    value = getpass.getpass(f"{path}: ", stream=sys.stderr)
    if not value:
        raise SystemExit("secret input refused")
    files.append({"path": path, "content": value})
json.dump({"schema_version": 1, "files": files}, sys.stdout, separators=(",", ":"))
PY
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config --identity /var/lib/wildstone/custody/age.key --runtime /run/wildstone/secrets verify
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config --identity /var/lib/wildstone/custody/age.key --runtime /run/wildstone/secrets project arcane
for secret in /run/wildstone/secrets/current/arcane/encryption-key
do
  test -f "$secret"
  test "$(stat -Lc '%U:%G %a' "$secret")" = 'root:root 600'
  stat -Lc '%U:%G %a %n' "$secret"
done
```

On a genuinely empty `/app/data`, Arcane creates the configured `wildstone-operator`
with a random password and writes mode-`0600` `/app/data/initial-admin-password`.
The Web UI requires a first-sign-in password change; this is not an open admin claim. Retrieve that file only from an
audited **private terminal** into the host's tmpfs-backed `/run`; never copy it
to a persistent path. Nothing below places the value in chat, logs, argv, or the
environment:

```bash
install -d -o root -g root -m 0700 /run/wildstone/arcane-first-login
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml cp arcane:/app/data/initial-admin-password /run/wildstone/arcane-first-login/initial-admin-password
chown root:root /run/wildstone/arcane-first-login/initial-admin-password
chmod 0600 /run/wildstone/arcane-first-login/initial-admin-password
stat -Lc '%U:%G %a %n' /run/wildstone/arcane-first-login/initial-admin-password
cat /run/wildstone/arcane-first-login/initial-admin-password > /dev/tty
```

In this private terminal, change the password during the first sign in as
`wildstone-operator`, sign out, and sign in again with the changed password.
Verify the old bootstrap password is
rejected. Only after that verification, securely remove the tmpfs copy:

```bash
truncate -s 0 /run/wildstone/arcane-first-login/initial-admin-password
rm -f /run/wildstone/arcane-first-login/initial-admin-password
rmdir /run/wildstone/arcane-first-login
```

The first-login change above is an interactive bootstrap action. For any later
current-password rotation on Arcane v3.2.1, use its exact
`POST /api/auth/password` contract. This bounded same-origin stdlib client keeps
all three password entries in memory, uses an in-memory cookie jar (or the login
bearer session when returned), refuses redirects, sends exactly
`currentPassword` and `newPassword`, and treats the mutation response as
non-authoritative. Even after a transport failure it performs bounded fresh,
independent logins with candidate and prior values. Candidate-only means
committed, prior-only means not committed, and both/neither require manual
recovery. It writes no password to argv, environment, output, or files:

```python
# arcane-current-password-rotation
import getpass
import http.client
import http.cookiejar
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://arcane.wildstone.home.arpa"
USERNAME = "wildstone-operator"
MAX_RESPONSE = 65536
TIMEOUT = 10

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None

def _opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    ), jar

def _post(opener, base, path, payload, auth=None):
    origin = urllib.parse.urlsplit(base)
    if origin.scheme not in {"https", "http"} or not origin.netloc or origin.path not in {"", "/"}:
        raise RuntimeError("invalid Arcane origin")
    target = base.rstrip("/") + path
    parsed = urllib.parse.urlsplit(target)
    if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc):
        raise RuntimeError("cross-origin request refused")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if auth:
        headers["Authorization"] = auth
    request = urllib.request.Request(
        target,
        data=json.dumps(payload, separators=(",", ":")).encode(),
        headers=headers,
        method="POST",
    )
    try:
        response = opener.open(request, timeout=TIMEOUT)
        status = response.status
        raw = response.read(MAX_RESPONSE + 1)
        response.close()
    except urllib.error.HTTPError as error:
        status = error.code
        raw = error.read(MAX_RESPONSE + 1)
        error.close()
    if len(raw) > MAX_RESPONSE:
        raise RuntimeError("Arcane response exceeds bound")
    return status, json.loads(raw or b"{}")

def _login(base, password, *, must_succeed):
    opener, jar = _opener()
    status, document = _post(opener, base, "/api/auth/login", {"username": USERNAME, "password": password})
    if not must_succeed:
        expected = (
            status == 401
            and isinstance(document, dict)
            and document.get("title") == "Unauthorized"
            and document.get("status") == 401
            and document.get("detail") == "Invalid username or password"
        )
        if not expected:
            raise RuntimeError("old Arcane password was not rejected")
        return None, None
    if status != 200:
        raise RuntimeError("Arcane login failed")
    data = document.get("data") if isinstance(document, dict) else None
    token = data.get("accessToken") or data.get("access_token") if isinstance(data, dict) else None
    auth = "Bearer " + token if isinstance(token, str) and token else None
    if not auth and not any(True for _ in jar):
        raise RuntimeError("Arcane login returned no session")
    return opener, auth

def _credential_accepted(base, password):
    opener, jar = _opener()
    status, document = _post(opener, base, "/api/auth/login", {"username": USERNAME, "password": password})
    if status == 200:
        data = document.get("data") if isinstance(document, dict) else None
        token = data.get("accessToken") or data.get("access_token") if isinstance(data, dict) else None
        if (isinstance(token, str) and token) or any(True for _ in jar):
            return True
        raise RuntimeError("manual recovery: successful login returned no session")
    rejected = (
        status == 401
        and isinstance(document, dict)
        and document.get("title") == "Unauthorized"
        and document.get("status") == 401
        and document.get("detail") == "Invalid username or password"
    )
    if rejected:
        return False
    raise RuntimeError("manual recovery: login outcome is not authoritative")

def main(get_secret=getpass.getpass, base=BASE, emit=print):
    current = get_secret("Current Arcane password: ")
    new = get_secret("New Arcane password: ")
    confirm = get_secret("Confirm new Arcane password: ")
    if not current or not new or new != confirm or current == new:
        raise RuntimeError("password input refused")
    opener, auth = _login(base, current, must_succeed=True)
    try:
        _post(
            opener,
            base,
            "/api/auth/password",
            {"currentPassword": current, "newPassword": new},
            auth,
        )
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException, json.JSONDecodeError):
        pass
    candidate_accepted = _credential_accepted(base, new)
    prior_accepted = _credential_accepted(base, current)
    if candidate_accepted and not prior_accepted:
        emit("Arcane current password rotation verified: committed")
        return
    if prior_accepted and not candidate_accepted:
        raise RuntimeError("Arcane password rotation not committed")
    raise RuntimeError("Arcane password rotation requires manual recovery")

if __name__ == "__main__":
    main()
```

Run that block only in the private terminal. Current-password rotation changes
only the database credential; retain the stable encryption key unchanged. No
SOPS bootstrap-password update, reprojection or recreation is needed. Future empty-state
recovery uses a fresh native generated bootstrap password, never a fake unused secret.
Existing accounts/database are never reset by the installer.

### Guided installer handoff and pinned source proof

The CLI checks the exact image/configuration, health and trusted HTTPS public
`authLocalEnabled=true` / `oidcEnabled=false` settings. Its receipt is
`operator-first-sign-in-pending`, **not** authenticated administrator readiness.
After Homarr/boot setup it offers an explicit `reveal` action on the foreground
controlling `/dev/tty` only. Use a private, nonrecorded SSH/console; the installer
cannot detect a terminal recorder. Secret output never goes to stdout/stderr.
Skipping or lacking a controlling TTY leaves the operator action pending. Private
local fallback (never pipe/capture it or paste into chat):

```bash
sudo sh -c 'cat /srv/wildstone/platform/arcane/data/initial-admin-password > /dev/tty'
```

Sign in at `https://arcane.wildstone.home.arpa` as `wildstone-operator` and change
the password. Existing accounts use their current credentials; a retained initial
file may be stale and is never a reset authority. Remove the native initial file
only after successful password change and independent sign-in verification.
The optional administrator login probe is a separate diagnostic requiring a
privately supplied credential; installation and reboot acceptance do not call it.

Verified upstream tag `v3.2.1` (tag object
`cddbdf34522efc3a05be7b9d156d2e3b7d187d25`, peeled commit
`e48ad82dc0ff0531e909bf86006a251b4112b416`):
- `backend/internal/config/config.go`: default admin enabled, optional configurable
  username, empty default password; canonical Compose leaves the password unset.
- `backend/internal/user/service.go:565-660`: empty state uses `rand.Text()`, writes
  `initial-admin-password` with mode 0600, sets `RequiresPasswordChange=true`, grants
  the global admin role; an existing global admin returns without password changes.
- `backend/internal/auth/service.go` password-change operation allowlist and
  frontend auth layouts enforce first-login rotation. `auth/module.go` has no
  unauthenticated signup; user creation uses authenticated permissions.
- `backend/internal/settings/{model,handler,module}.go`: the unauthenticated public
  snapshot includes local-auth and OIDC state. No credentials are sent by this gate.

### Encryption-key non-rotation contract

The pinned Arcane
[v3.2.1 release](https://github.com/getarcaneapp/arcane/releases/tag/v3.2.1)
and its authoritative
[installation documentation](https://getarcane.app/docs/get-started/installation)
describe supplying `ARCANE_ENCRYPTION_KEY`, but provide **no supported in-place
key migration** for v3.2.1. Therefore key rotation fails closed. Do not seal,
project, replace, or test a different encryption key against existing
`/app/data`; do not recreate Arcane with one; and do not invent a migration
command.

Abort a requested rotation. Create and verify the encrypted backup below while
retaining the old key in independent escrow, leave the running projection and
`/app/data` unchanged, and escalate to Arcane upstream with the pinned version,
source and target key-custody design, and a request for a documented migration
procedure. A future change may proceed only after that procedure is reviewed,
tested against a disposable restored copy, and approved separately. Until then,
the old key remains required custody material.

## Validate, start, and inspect

Render and validate before pulling. The route fixture proves the future
installer contract; it does not install or reload Caddy. Alias checking follows
startup because it reads the actual shared network.

```bash
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml config
python3 tools/architecture/check_boundaries.py
python3 tools/architecture/check_compose.py
python3 platform/caddy/routes.py validate --routes platform/arcane/routes.fixture.json
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml pull
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml up -d --wait --wait-timeout 180
python3 platform/caddy/routes.py check-aliases --routes platform/arcane/routes.fixture.json --network wildstone-routing
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml ps
```

Use bounded health and log inspection only in the private operator terminal.
Logs can contain credential-adjacent server text; never publish or attach them.

```bash
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml logs --since 10m --tail 200 arcane
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml ps
```

## Manual digest-only image update and exact rollback

This is a separately approved host change, not an automatic updater. Run it only
from a clean reviewed checkout in the private root terminal. It captures the
prior exact digest, accepts only another exact SHA-256 digest, proves that digest
is a Linux/AMD64 image, changes only Arcane's pinned image reference, renders and
runs both validators, pulls, and recreates only Arcane. No mutable tag may be
used. This repository documentation does not authorize running the block on a
live host.

```bash
# arcane-image-update-script
set -Eeuo pipefail
cd /srv/wildstone
install -d -o root -g root -m 0755 /run/lock
exec 9>/run/lock/wildstone-arcane-image-update.lock
flock -n 9 || { echo 'refuse: Arcane image update already in progress' >&2; exit 73; }
compose_file=platform/arcane/compose.yaml
lock_file=platform/arcane/image.lock
journal_file=platform/arcane/.arcane-image-pin-transaction.json
compose=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f "$compose_file")
python3 platform/arcane/pin_transaction.py recover --compose "$compose_file" --lock "$lock_file" --journal "$journal_file"
test -z "$(git status --porcelain)"
prior_ref="$(python3 - "$compose_file" "$lock_file" <<'PY'
import pathlib, re, sys
compose, lock = map(pathlib.Path, sys.argv[1:])
text = compose.read_text(encoding="utf-8")
refs = re.findall(r"(?m)^\s*image:\s*(ghcr\.io/getarcaneapp/manager(?:\:v3\.2\.1)?@sha256:[0-9a-f]{64})\s*$", text)
locked = lock.read_text(encoding="utf-8").strip()
if len(refs) != 1 or refs[0] != locked:
    raise SystemExit("refuse: Compose and canonical image lock differ")
print(locked)
PY
)"
printf 'Candidate sha256 digest: ' >&2
read -r candidate_digest
[[ "$candidate_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo 'refuse: exact sha256 digest required' >&2; exit 2; }
image_name="${prior_ref%@sha256:*}"
candidate_ref="$image_name@$candidate_digest"
test "$candidate_ref" != "$prior_ref"
docker image pull --platform linux/amd64 "$candidate_ref"
test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$candidate_ref")" = linux/amd64
replace_pins() {
  python3 platform/arcane/pin_transaction.py transition --compose "$compose_file" --lock "$lock_file" --journal "$journal_file" --prior "$1" --candidate "$2" --target candidate
}
release_image_lock() {
  flock -u 9
  exec 9>&-
}
assert_pin_diff() {
  expected="$(printf '%s\n%s' "$compose_file" "$lock_file")"
  test "$(git diff --name-only)" = "$expected"
}
qualification_suite() {
  python3 -m unittest discover -s platform/arcane/tests -p 'test_*.py' -v
  python3 tools/architecture/check_compose.py
  python3 tools/architecture/check_boundaries.py
  python3 platform/arcane/tests/real_arcane_smoke.py
}
verify_arcane() {
  "${compose[@]}" config --quiet
  if test "${1:-candidate}" = candidate; then assert_pin_diff; else test -z "$(git diff --name-only)"; fi
  python3 - "$compose_file" "$lock_file" <<'PY'
import pathlib, re, sys
compose, lock = map(pathlib.Path, sys.argv[1:])
reference = lock.read_text(encoding="utf-8").strip()
if len(re.findall(r"(?m)^\s*image:\s*" + re.escape(reference) + r"\s*$", compose.read_text(encoding="utf-8"))) != 1:
    raise SystemExit("refuse: candidate pin contract is inconsistent")
PY
  "${compose[@]}" pull arcane
  "${compose[@]}" up -d --force-recreate --wait --wait-timeout 180 arcane
  container_id="$("${compose[@]}" ps -q arcane)"
  test -n "$container_id"
  test "$(docker inspect --format '{{.State.Health.Status}}' "$container_id")" = healthy
  "${compose[@]}" logs --since 10m --tail 200 arcane
  python3 platform/arcane/ownership.py status --repo /srv/wildstone/config --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json --host-id "$WILDSTONE_HOST_ID"
  qualification_suite
}
rollback_image() {
  trap - ERR
  python3 platform/arcane/pin_transaction.py transition --compose "$compose_file" --lock "$lock_file" --journal "$journal_file" --prior "$prior_ref" --candidate "$candidate_ref" --target prior
  git restore --staged -- "$compose_file" "$lock_file"
  test -z "$(git diff --name-only)"
  verify_arcane restored
  echo 'restored the complete prior pin contract; keep the failed candidate uncommitted' >&2
  release_image_lock
}
commit_candidate() {
  trap rollback_image ERR
  qualification_suite
  assert_pin_diff
  git add -- "$compose_file" "$lock_file"
  expected="$(printf '%s\n%s' "$compose_file" "$lock_file")"
  test "$(git diff --cached --name-only)" = "$expected"
  git commit -m "ops(arcane): update reviewed image pin"
  trap - ERR
  release_image_lock
}
trap rollback_image ERR
replace_pins "$prior_ref" "$candidate_ref"
assert_pin_diff
verify_arcane
trap - ERR
```

After `verify_arcane` succeeds, use the private Caddy URL to sign in as the local
`wildstone-operator`; verify the login, administrator view, existing Arcane
state/database identity, and every expected canonical project.
Compare the ownership status with the pre-change report. If any command or that
manual verification fails, invoke `rollback_image` before leaving the root
shell: it restores the prior exact digest, rerenders, reruns both validators,
pulls, recreates only Arcane, and repeats health/status verification. Then repeat
the private login, state, and projects checks against the restored version.
After those manual checks succeed, invoke `commit_candidate`; it reruns the full
Arcane unit suite, both validators, and real isolated smoke before staging and
committing exactly `compose.yaml` plus `image.lock`. Otherwise invoke
`rollback_image`, retain the exact prior contract, and review bounded logs
privately.

Two-file publication is not atomic. Before the first replacement,
`pin_transaction.py` writes and fsyncs a mode-0600 journal containing only the
prior/candidate references and expected per-file hashes/modes. Every update or
rollback invocation recovers that journal to the prior state before normal
work. Recovery accepts only journaled prior/candidate hashes, repairs and fsyncs
both files, then removes and directory-fsyncs the journal and private staging
artifacts. `rollback_image` also accepts an unjournaled mixed prior/candidate
pair and converges both files to the prior pin before touching the index. Any
third or ambiguous state is rejected with the journal retained for manual
review.

A failed verification therefore requires rollback to restore the prior exact
digest; it is never accepted as a partial update.
Image rollback preserves `/srv/wildstone/platform/arcane/data` unchanged.

## Unified catalog custody

[`catalog/README.md`](../../catalog/README.md) is the canonical operator contract
for project paths, states, publication/adoption/reset actions, the root-owned
transaction lock, Arcane writer fence, private diff/source/quarantine custody,
exact commit read-back, and journal recovery. This runbook does not duplicate or
override it.

Arcane's direct declared project bind is read-only and includes only
`/srv/wildstone/config/projects`; no `.git`, repository, Git credential, private
key, or repository write bind is declared. This is not a containment or
security boundary: Arcane's rootful Docker authority is host-root-equivalent and
can mount, read, or write any host path. The model relies on operator trust. All
durable projects use `/srv/wildstone/config/projects/<project>`. Keep preserves bytes; publish, adopt, and
deliberate reset are explicit actions, never inferred states. The catalog
publisher does not deploy or restart an application and does not mutate its data.

Before any publisher action, hold `/run/lock/wildstone-catalog.lock`, stop Arcane
through its exact Compose project, verify it is stopped, and retain that fence
through exact commit read-back, classification, and recovery. Use the executable
`python3 -m catalog prepare`, `publish`, `status`, and `recover` commands and exact
required inputs in the canonical catalog runbook; there is no
`catalog.publication prepare` command. Unknown or unassigned hosts fail closed.
Application deployment always needs separate approval.

## Encrypted backup and staged restore

Back up the complete `/srv/wildstone/platform/arcane/data` tree while Arcane is
stopped so its database is consistent. Separately retain a clean local Git
bundle containing reviewed configuration/ciphertext and an age-encrypted escrow
of `/var/lib/wildstone/custody/age.key` addressed to an independent recovery
recipient. The recovery private key stays off-host and outside all three
artifacts. Never include projected plaintext under `/run/wildstone/secrets`,
`/var/run/docker.sock`, application stack data, or project-definition source custody in
the Arcane state archive.

Conceptual verified outputs are:

- `/media/offline/arcane-state.tar.age`
- `/media/offline/configuration.bundle`
- `/media/offline/deployment-identity.age`

```bash
# arcane-backup-script
set -Eeuo pipefail
umask 077
compose=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml)
arcane_stopped=0
backup_cleanup() {
  if (( arcane_stopped )); then
    "${compose[@]}" up -d --wait --wait-timeout 180 arcane
  fi
  if test -d /run/wildstone/arcane-backup; then rm -r /run/wildstone/arcane-backup; fi
}
trap backup_cleanup EXIT
install -d -o root -g root -m 0700 /run/wildstone/arcane-backup
test -z "$(git -C /srv/wildstone/config status --porcelain)"
"${compose[@]}" stop arcane
arcane_stopped=1
python3 - /srv/wildstone/platform/arcane/data /run/wildstone/arcane-backup/source-manifest.json <<'PY'
# arcane-source-manifest
import hashlib, json, stat, sys
from pathlib import Path
root, output = Path(sys.argv[1]), Path(sys.argv[2])
records = []
for path in [root, *sorted(root.rglob("*"), key=lambda item: item.relative_to(root.parent).as_posix().encode())]:
    metadata = path.lstat()
    record = {"gid": metadata.st_gid, "mode": stat.S_IMODE(metadata.st_mode), "path": path.relative_to(root.parent).as_posix(), "uid": metadata.st_uid}
    if stat.S_ISDIR(metadata.st_mode):
        record.update(type="directory", size=0)
    elif stat.S_ISREG(metadata.st_mode):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        record.update(type="file", size=metadata.st_size, sha256=digest.hexdigest())
    elif stat.S_ISLNK(metadata.st_mode):
        target = path.readlink().as_posix()
        record.update(type="symlink", size=len(target.encode()), target=target)
    else:
        raise SystemExit("refuse: unsupported Arcane data entry")
    records.append(record)
output.write_text(json.dumps(records, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
PY
cat > /run/wildstone/arcane-backup/verify-archive.py <<'PY'
# arcane-archive-manifest
import hashlib, json, sys, tarfile
records = []
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as archive:
    for member in archive:
        path = member.name.removeprefix("./").rstrip("/")
        record = {"gid": member.gid, "mode": member.mode, "path": path, "uid": member.uid}
        if member.isdir():
            record.update(type="directory", size=0)
        elif member.isfile():
            stream = archive.extractfile(member)
            if stream is None:
                raise SystemExit("refuse: unreadable archive member")
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            record.update(type="file", size=member.size, sha256=digest.hexdigest())
        elif member.issym():
            record.update(type="symlink", size=len(member.linkname.encode()), target=member.linkname)
        else:
            raise SystemExit("refuse: unsupported archive member")
        records.append(record)
with open(sys.argv[1], "w", encoding="utf-8") as output:
    json.dump(sorted(records, key=lambda item: item["path"].encode()), output, sort_keys=True, separators=(",", ":"))
    output.write("\n")
PY
tar --create --numeric-owner --acls --xattrs --directory /srv/wildstone/platform/arcane data | age --recipients-file /media/offline/recovery-recipient.txt --output /media/offline/arcane-state.tar.age
age --decrypt --identity /media/offline/recovery.key /media/offline/arcane-state.tar.age | tar --list --file -
age --decrypt --identity /media/offline/recovery.key /media/offline/arcane-state.tar.age | python3 /run/wildstone/arcane-backup/verify-archive.py /run/wildstone/arcane-backup/archive-manifest.json
cmp /run/wildstone/arcane-backup/source-manifest.json /run/wildstone/arcane-backup/archive-manifest.json
python3 - <<'PY'
from pathlib import Path
from recovery.secret_custody import RecoveryRunner, export_custody, snapshot_repository
runner = RecoveryRunner()
snapshot_repository(Path("/srv/wildstone/config"), Path("/media/offline/configuration.bundle"), runner)
recipient = Path("/media/offline/recovery-recipient.txt").read_text(encoding="utf-8").strip()
export_custody(Path("/var/lib/wildstone/custody/age.key"), recipient, Path("/media/offline/deployment-identity.age"), runner)
PY
"${compose[@]}" up -d --wait --wait-timeout 180 arcane
arcane_stopped=0
backup_cleanup
trap - EXIT
```

Restore only into an absent or empty staged destination. The live Arcane service
is stopped only to make before/after proof stable; its destination is never a
restore target. First hash a deterministic metadata-preserving archive of the
live tree. Verify the Git bundle, restore the repository and escrow, verify SOPS
ciphertext and an Arcane-only projection in tmpfs, then decrypt state only into
`/srv/wildstone-recovery/arcane-data`. List owner/group/mode metadata and verify
that files are nonempty. Finally hash the unchanged live tree again and require
byte-for-byte equality of the proof files.

The staged state is offline and isolated from the production data path. A login
check is not feasible without publishing a second HTTP endpoint or promoting
state: Caddy is the only publisher, so this runbook deliberately performs
neither. Database/archive integrity plus SOPS projection are the offline checks;
a login is a separately approved promotion test. Stop here: there is no live
promotion, replacement, DNS, Caddy, or fencing command. Promoting staged state
requires separate explicit approval.

```bash
# arcane-staged-restore-script
set -Eeuo pipefail
umask 077
compose=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml)
arcane_stopped=0
restore_cleanup() {
  if test -d /run/wildstone/staged-secrets; then
    find /run/wildstone/staged-secrets -xdev -type f -exec truncate -s 0 {} +
    rm -r /run/wildstone/staged-secrets
  fi
  if (( arcane_stopped )); then
    "${compose[@]}" up -d --wait --wait-timeout 180 arcane
    arcane_stopped=0
  fi
}
trap restore_cleanup EXIT
install -d -o root -g root -m 0700 /run/wildstone/arcane-restore-proof
install -d -o root -g root -m 0700 /srv/wildstone-recovery
"${compose[@]}" stop arcane
arcane_stopped=1
tar --sort=name --mtime='UTC 1970-01-01' --numeric-owner --acls --xattrs --directory /srv/wildstone/platform/arcane --create data | sha256sum > /run/wildstone/arcane-restore-proof/live_before.sha256
LC_ALL=C find /srv/wildstone/platform/arcane/data -xdev -printf '%P\0%y\0%m\0%U\0%G\0%s\0' | sort -z > /run/wildstone/arcane-restore-proof/live_before.stat
test ! -e /srv/wildstone-recovery/staged-config || test -z "$(find /srv/wildstone-recovery/staged-config -mindepth 1 -maxdepth 1 -print -quit)"
test ! -e /srv/wildstone-recovery/arcane-data || test -z "$(find /srv/wildstone-recovery/arcane-data -mindepth 1 -maxdepth 1 -print -quit)"
git bundle verify /media/offline/configuration.bundle
age --decrypt --identity /media/offline/recovery.key /media/offline/arcane-state.tar.age | tar --numeric-owner --full-time --list --file -
python3 - <<'PY'
from pathlib import Path
from recovery.secret_custody import RecoveryRunner, restore
restore(Path("/media/offline/configuration.bundle"), Path("/media/offline/deployment-identity.age"), Path("/media/offline/recovery.key"), Path("/srv/wildstone-recovery/staged-config"), RecoveryRunner())
PY
install -d -o root -g root -m 0700 /run/wildstone/staged-secrets
python3 -m bootstrap.secret_custody --repo /srv/wildstone-recovery/staged-config/repository --identity /srv/wildstone-recovery/staged-config/custody/age.key --runtime /run/wildstone/staged-secrets verify
python3 -m bootstrap.secret_custody --repo /srv/wildstone-recovery/staged-config/repository --identity /srv/wildstone-recovery/staged-config/custody/age.key --runtime /run/wildstone/staged-secrets project arcane
stat -Lc '%U:%G %a %n' /run/wildstone/staged-secrets/current/arcane/encryption-key
install -d -o root -g root -m 0700 /srv/wildstone-recovery/arcane-data
age --decrypt --identity /media/offline/recovery.key /media/offline/arcane-state.tar.age | tar --extract --numeric-owner --same-owner --acls --xattrs --directory /srv/wildstone-recovery/arcane-data --strip-components 1
stat -c '%u:%g %a %n' /srv/wildstone-recovery/arcane-data
find /srv/wildstone-recovery/arcane-data -xdev -type f -size +0 -print -quit | grep -q .
tar --sort=name --mtime='UTC 1970-01-01' --numeric-owner --acls --xattrs --directory /srv/wildstone/platform/arcane --create data | sha256sum > /run/wildstone/arcane-restore-proof/live_after.sha256
LC_ALL=C find /srv/wildstone/platform/arcane/data -xdev -printf '%P\0%y\0%m\0%U\0%G\0%s\0' | sort -z > /run/wildstone/arcane-restore-proof/live_after.stat
cmp /run/wildstone/arcane-restore-proof/live_before.sha256 /run/wildstone/arcane-restore-proof/live_after.sha256
cmp /run/wildstone/arcane-restore-proof/live_before.stat /run/wildstone/arcane-restore-proof/live_after.stat
restore_cleanup
trap - EXIT
```

## Break-glass without Arcane, Caddy, or shared sign-in

Arcane unavailable or stopped is a management-plane outage only. Existing
application stacks remain running and direct SSH plus Compose remain available
when Arcane, Homarr, Authelia, and Caddy are unavailable. Enter the remote root
shell, inspect the exact application project directly, and operate only its
reviewed Compose file. Arcane recovery itself is equally direct:

```bash
ssh operator@arcane-host.home.arpa
sudo -i
cd /srv/wildstone
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml ps
docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml ps
docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml stop
docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml up -d --wait --wait-timeout 180
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml stop arcane
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml up -d arcane
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml up -d --force-recreate arcane
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml up -d --wait --wait-timeout 180 arcane
```

A recreate preserves `/app/data`; a reset or rollback of a managed definition
never touches application data. Do not use broad cleanup, volume deletion,
automatic checkout/reconciliation, or Git write-back as recovery shortcuts.