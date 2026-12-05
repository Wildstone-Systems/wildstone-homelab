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

## Audited root shell and host layout

Enter one audited root shell and run all following Git, custody, Compose,
backup, and recovery commands from `/srv/wildstone`:

```bash
sudo -i
cd /srv/wildstone
install -d -o root -g root -m 0700 /srv/wildstone/platform/arcane/data
install -d -o root -g root -m 0700 /srv/wildstone/platform/arcane/projects
install -d -o root -g root -m 0700 /srv/wildstone/config/projects
install -d -o root -g root -m 0700 /srv/wildstone/config/platform/arcane
install -d -o root -g root -m 0700 /run/wildstone/secrets
test -e /srv/wildstone/config/platform/arcane/compose.env || install -o root -g root -m 0600 /dev/null /srv/wildstone/config/platform/arcane/compose.env
docker network inspect wildstone-routing >/dev/null 2>&1 || docker network create wildstone-routing
docker network inspect wildstone-routing
```

Create `compose.env` with a private editor. It contains only paths, PUID/PGID,
the routing-network name, and the exact trusted-proxy CIDR. It never contains a
password or encryption key. Mount only the managed project subtree; never mount
the local Git `.git` directory into Arcane.

## SOPS/age projection and first local administrator

The host-local configuration repository stores `secrets/arcane.sops.json`.
Its closed v1 plaintext document has exactly `arcane/encryption-key` and
`arcane/initial-admin-password`. The encryption key is stable custody material
for `/app/data`; losing or changing it can make encrypted Arcane state
unreadable. The initial administrator password is bootstrap input only: Arcane
uses it only when creating the first administrator.

This producer reads both values from the private controlling terminal and sends
the JSON document only over standard input. Nothing prints a secret or places
one in argv, environment, shell history, or a plaintext file:

```bash
# arcane-secret-producer
python3 - <<'PY' | python3 -m bootstrap.secret_custody --repo /srv/wildstone/config --identity /var/lib/wildstone/custody/age.key --runtime /run/wildstone/secrets seal arcane
import getpass
import json
import sys

paths = ("arcane/encryption-key", "arcane/initial-admin-password")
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
for secret in /run/wildstone/secrets/current/arcane/encryption-key /run/wildstone/secrets/current/arcane/initial-admin-password
do
  test -f "$secret"
  test "$(stat -Lc '%U:%G %a' "$secret")" = 'root:root 600'
  stat -Lc '%U:%G %a %n' "$secret"
done
```

On a genuinely empty `/app/data`, the configured `wildstone-operator` and
projected initial password create the first local administrator. Arcane can also
write `/app/data/initial-admin-password`. Retrieve that file only from an
audited **private terminal** into the host's tmpfs-backed `/run`; never copy it
to a persistent path. Nothing below places the value in chat, logs, argv, or the
environment:

```bash
install -d -o root -g root -m 0700 /run/wildstone/arcane-first-login
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml cp arcane:/app/data/initial-admin-password /run/wildstone/arcane-first-login/initial-admin-password
chown root:root /run/wildstone/arcane-first-login/initial-admin-password
chmod 0600 /run/wildstone/arcane-first-login/initial-admin-password
stat -Lc '%U:%G %a %n' /run/wildstone/arcane-first-login/initial-admin-password
cat /run/wildstone/arcane-first-login/initial-admin-password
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

Run that block only in the private terminal. Afterwards, update the SOPS
`initial-admin-password` input **separately** for future intentional empty-state
recovery. Read the already projected stable encryption key in-process, pair it
with a new random bootstrap value as a complete two-file generation, then verify
and project it. Hash comparison proves the key bytes did not change:

```bash
install -d -o root -g root -m 0700 /run/wildstone/arcane-key-proof
sha256sum /run/wildstone/secrets/current/arcane/encryption-key | cut -d' ' -f1 > /run/wildstone/arcane-key-proof/before.sha256
python3 - <<'PY' | python3 -m bootstrap.secret_custody --repo /srv/wildstone/config --identity /var/lib/wildstone/custody/age.key --runtime /run/wildstone/secrets seal arcane
import getpass, json, pathlib, sys
stable_key = pathlib.Path("/run/wildstone/secrets/current/arcane/encryption-key").read_text(encoding="utf-8")
future_bootstrap = getpass.getpass("Future empty-state bootstrap password: ", stream=sys.stderr)
if not stable_key or not future_bootstrap:
    raise SystemExit("secret input refused")
json.dump({"schema_version": 1, "files": [
    {"path": "arcane/encryption-key", "content": stable_key},
    {"path": "arcane/initial-admin-password", "content": future_bootstrap},
]}, sys.stdout, separators=(",", ":"))
PY
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config --identity /var/lib/wildstone/custody/age.key --runtime /run/wildstone/secrets verify
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config --identity /var/lib/wildstone/custody/age.key --runtime /run/wildstone/secrets project arcane
sha256sum /run/wildstone/secrets/current/arcane/encryption-key | cut -d' ' -f1 > /run/wildstone/arcane-key-proof/after.sha256
cmp /run/wildstone/arcane-key-proof/before.sha256 /run/wildstone/arcane-key-proof/after.sha256
rm -f /run/wildstone/arcane-key-proof/before.sha256 /run/wildstone/arcane-key-proof/after.sha256
rmdir /run/wildstone/arcane-key-proof
docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml up -d --force-recreate --wait --wait-timeout 180 arcane
```

That projection/recreate does **not** rotate the current database password;
existing `/app/data` ignores the bootstrap input. Verify the API-rotated password
again after recreation. The encryption key must remain byte-for-byte unchanged.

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
state/database identity, and every expected managed and Arcane-local project.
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

## Ownership status and deliberate decisions

Local Git is authoritative for reviewed canonical definitions. The read-only
reporter derives these states:

- `managed`: a catalog-backed project exactly matches its separate catalog
  provenance and desired digest, with clean index and worktree evidence.
- `modified`: a catalog-backed definition is cleanly committed but differs from
  its catalog provenance.
- `custom`: a cleanly committed project intentionally has no catalog provenance.
- `dirty`: tracked, staged, untracked, renamed, deleted, mode, or content
  differences exist. This is evidence, never persisted ownership.
- `pending`: a validated canonical project exists without verified HEAD
  publication. It has no automatic backup or recovery promise.

The reporter provides a bounded point-in-time observation, not writer fencing. It
uses descriptor-relative forward and reverse content traversals, then a final
metadata/namespace sweep before rechecking pinned HEAD and index evidence and
classifying protected states. Publication must separately fence writers for its
entire transaction; a clean status report is not a publication lock.

Run status before and after every managed edit or deployment review. Exit 0 is
clean, 1 is modified, and 2 is invalid or unsafe:

```bash
python3 platform/arcane/ownership.py status --repo /srv/wildstone/config --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json --host-id "$WILDSTONE_HOST_ID"
```

### Keep modified

Leave the bytes byte-for-byte untouched, retain the path-only `modified` report, and do not
refresh deployment from the baseline. Keeping a modification is not adoption.

```bash
python3 platform/arcane/ownership.py status --repo /srv/wildstone/config --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json --host-id "$WILDSTONE_HOST_ID"
```

### Diff privately

Replace `<project>` only after checking it is the named canonical metadata path.
Diffs can contain configuration values and stay in the private terminal; CI and
smoke evidence receive only paths/statuses.

```bash
git -C /srv/wildstone/config status --short -- projects/<project>
git -C /srv/wildstone/config diff --no-ext-diff -- projects/<project>
```

### Adopt a reviewed custom edit

Render and validate the named project. Run status and take its read-only
`observed_sha256` as the proposed `desired_configuration_sha256`; review that
exact digest, the project definition, and canonical `project.metadata.json`
together. Clear catalog provenance because a locally adopted definition is
custom, then stage and commit the definition and metadata in the same local-Git
commit. No push is implied. Require final state `custom` and clean status before
deployment. Catalog-backed projects remain `managed` only while their separate
provenance and desired digest exactly match the bundled catalog.

```bash
docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml config
python3 tools/architecture/check_compose.py
python3 platform/arcane/ownership.py status --repo /srv/wildstone/config --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json --host-id "$WILDSTONE_HOST_ID"
git -C /srv/wildstone/config diff -- projects/<project>
git -C /srv/wildstone/config add -- projects/<project>
git -C /srv/wildstone/config diff --cached -- projects/<project>
git -C /srv/wildstone/config commit -m 'ops(arcane): adopt reviewed custom project'
python3 platform/arcane/ownership.py status --repo /srv/wildstone/config --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json --host-id "$WILDSTONE_HOST_ID"
```

### Adopt an Arcane-local project

Arcane-local adoption must exclude secrets and state as well as every other
runtime artifact.

First review a one-path-per-line allowlist containing definition files only. It
must include `compose.yaml` and may include reviewed, non-secret static config.
It must not include `.env`, secret, key, token, password, database, volume,
state, log, socket, `.git`, symlink, device, or runtime files. One root-owned
host-local lock serializes the entire adoption from preflight through recovery,
commit verification, deployment, and inspection; a second session refuses
before touching project or Git state. Immediately before commit, the procedure
rechecks `HEAD`, rejects every unstaged or untracked path, and validates the
complete NUL-delimited cached path set rather than trusting the path-limited
review display. The path-limited `git commit --only` is defense in depth; any
unrelated staged path still aborts instead of being left hidden or committed.
The following bounded procedure first stops Arcane Manager through its exact
Compose project and verifies it is stopped, then stops the Arcane-local writer
without deleting data. Arcane stays stopped while ownership roots move and while
Git, deployment, and ownership checks run, so its UI/API cannot recreate the
local project during transfer. `safe_copy.py` opens each root once, validates the complete allowlist without
echoing rejected names, and walks source and destination components only through
retained directory descriptors with `O_DIRECTORY|O_NOFOLLOW`. It revalidates
component and file identities, rejects symlinks, special files, hardlinks,
unsafe modes, oversize/count/total bounds, overlaps, duplicates, case collisions,
control characters, and non-canonical relative paths. Each validated source file
is read from its `O_NOFOLLOW` descriptor and published mode `0600` through an
exclusive temporary file, atomic link, exact cleanup, and directory `fsync`.
No allowlist path is ever joined into an ambient absolute traversal. The
procedure then uses the supported read-only ownership helper to calculate
`observed_sha256`.

Relocation is refused before either writer is stopped when any bind mount would
resolve to a different host source. `compose_bind_guard.py` renders both the
resolved and `--no-path-resolution` real Compose models, records every effective
service mount (bind, named volume, tmpfs, and any other Compose mount type), its
source/name, target, and access options, plus every referenced top-level volume
definition. It models the proposed managed project directory. Relative short syntax (`./data`, `../shared`) and relative
long-syntax sources therefore fail closed. Named volumes and binds already using
the same canonical absolute source may proceed. A private candidate copy is
rendered against the proposed managed project directory before writer shutdown;
the published copy is rendered again before Git staging or deployment.
The guard opens the canonical `compose.yaml` and optional project `.env` without
following symlinks, rejects non-regular, oversized, hard-linked, include/extends,
or service `env_file` inputs, and passes only those bounded descriptors to
Compose. No implicit override or `COMPOSE_*` input is accepted. Compose runs in
an isolated process group with hard stdout/stderr ceilings and a deadline; any
diagnostic byte, overflow, timeout, or surviving pipe holder kills and reaps the
group and returns only the stable redacted refusal.

Source-shape validation uses exactly PyYAML `6.0.3` before Compose is invoked.
Its event pass bounds aggregate nodes, scalar bytes, and nesting depth and rejects
every anchor, alias/reference, merge key, explicit/custom tag, and cycle path
before construction. A duplicate-key-rejecting `BaseLoader` then constructs only
bounded mappings, sequences, and strings; quoted keys and flow style cannot hide
top-level `include` or service `extends`/`env_file`. Parser absence or version
drift fails closed, and CI installs and asserts the exact parser version.

Publication of an Arcane-authored project uses the host publisher only after the
Manager writer is stopped and observed stopped. The Manager stays stopped through
the publisher's commit read-back, ownership classification, and any recovery.
This procedure does not stop or start the application and does not deploy it.

```bash
# catalog-publication-writer-fence
set -Eeuo pipefail
umask 077
arcane_writable_root=/srv/wildstone/platform/arcane
source_custody_root=/srv/wildstone/private/catalog-source-custody
transaction_root=/srv/wildstone/private/catalog-publication-transactions
arcane_compose=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml)
timeout 120 "${arcane_compose[@]}" stop arcane
test -z "$("${arcane_compose[@]}" ps --status running -q arcane)"

# Establish two distinct private roots only after the Manager writer is fenced.
# The transaction root is exclusively for publisher-created publication-* sessions.
install -d -m 0700 "$source_custody_root" "$transaction_root"
test ! -L "$source_custody_root"
test ! -L "$transaction_root"
test "$(stat -c %a "$source_custody_root")" = 700
test "$(stat -c %a "$transaction_root")" = 700
test -z "$(find "$transaction_root" -mindepth 1 -maxdepth 1 -print -quit)"
arcane_real="$(realpath -e "$arcane_writable_root")"
custody_real="$(realpath -e "$source_custody_root")"
transaction_real="$(realpath -e "$transaction_root")"
test "$custody_real" != "$transaction_real"
case "$custody_real/" in "$arcane_real"/*|"$transaction_real"/*) exit 73 ;; esac
case "$transaction_real/" in "$arcane_real"/*|"$custody_real"/*) exit 73 ;; esac

# Relocate the exact source on one filesystem. The helper walks from a retained `/`
# descriptor one canonical component at a time without following links, rejects descriptor
# aliases and case collisions, and bounds every namespace/content pass under one deadline.
# It invokes renameat2(2) RENAME_NOREPLACE, retains and reverse-revalidates every source
# descriptor and content digest, revalidates dev+ino+type+mode, and fsyncs both parents.
source_device="$(stat -Lc %d "$source_root")"
custody_device="$(stat -Lc %d "$source_custody_root")"
test "$source_device" = "$custody_device"
source_identity="$(stat -Lc '%d:%i:%F' "$source_root")"
custody_session_id="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
custody_session="$source_custody_root/custody-$custody_session_id"
relocated_source="$custody_session/source"
python3 platform/arcane/source_custody.py relocate \
  --source "$source_root" --arcane-root "$arcane_writable_root" \
  --custody-root "$source_custody_root" --transaction-root "$transaction_root" \
  --session-id "$custody_session_id"
test ! -e "$source_root"
relocated_identity="$(stat -Lc '%d:%i:%F' "$relocated_source")"
test "$source_identity" = "$relocated_identity"
test "$(stat -Lc %a "$relocated_source")" = 500
relocated_real="$(realpath -e "$relocated_source")"
case "$relocated_real/" in "$arcane_real"/*|"$transaction_real"/*) exit 73 ;; esac
case "$relocated_real/" in "$custody_real"/*) : ;; *) exit 73 ;; esac
test -z "$(find "$transaction_root" -mindepth 1 -maxdepth 1 -print -quit)"
relocated_digest="$(python3 - "$relocated_source" <<'PY'
import sys
from pathlib import Path
from catalog.schema import inventory_project_files
from catalog.render import canonical_project_digest
files = inventory_project_files(Path(sys.argv[1]))
print(canonical_project_digest((item.path, item.executable, item.content) for item in files))
PY
)"
test -n "$relocated_digest"

python3 -m catalog publish \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/known-hosts.json \
  --host "$host_id" --project "$project" \
  --private-root "$transaction_root" \
  --source "$relocated_source" --allowlist "$allowlist" \
  --service-id "$service_id" \
  --catalog-source-root /srv/wildstone/config/catalog/bundled
python3 -m catalog status \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/known-hosts.json --host "$host_id"
test "$relocated_identity" = "$(stat -Lc '%d:%i:%F' "$relocated_source")"
test "$relocated_digest" = "$(python3 - "$relocated_source" <<'PY'
import sys
from pathlib import Path
from catalog.schema import inventory_project_files
from catalog.render import canonical_project_digest
files = inventory_project_files(Path(sys.argv[1]))
print(canonical_project_digest((item.path, item.executable, item.content) for item in files))
PY
)"
test -z "$(find "$transaction_root" -mindepth 1 -maxdepth 1 -print -quit)"

# On interruption run recovery under the same root lock before any other writer.
python3 -m catalog recover \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/known-hosts.json \
  --host "$host_id" --project "$project" \
  --private-root "$transaction_root"
test "$relocated_identity" = "$(stat -Lc '%d:%i:%F' "$relocated_source")"
test "$relocated_digest" = "$(python3 - "$relocated_source" <<'PY'
import sys
from pathlib import Path
from catalog.schema import inventory_project_files
from catalog.render import canonical_project_digest
files = inventory_project_files(Path(sys.argv[1]))
print(canonical_project_digest((item.path, item.executable, item.content) for item in files))
PY
)"
test -z "$(find "$transaction_root" -mindepth 1 -maxdepth 1 -print -quit)"
# Arcane remains stopped for manual recovery. Preserve the relocated read-only old source
# in custody until a separate deployment/migration approval proves one writer.
```

Routine catalog discovery runs a representative recovery set and reports the
exhaustive cases as skipped with the qualification flag in the reason. Release
qualification runs the complete deterministic 162-case boundary matrix plus 12
recovery re-entry cases explicitly:

```bash
python3 -m unittest discover -s catalog/tests -p 'test_*.py' -v
WILDSTONE_EXHAUSTIVE_RECOVERY_TESTS=1 python3 -m unittest catalog.tests.test_publication_recovery -v
```

The older full adoption qualification below remains historical executable
coverage until the Task 10 documentation migration replaces it.

```bash
# arcane-local-adoption-script
set -Eeuo pipefail
umask 077
cd /srv/wildstone
install -d -o root -g root -m 0755 /run/lock
exec 8>/run/lock/wildstone-arcane-adoption.lock
flock -n 8 || { echo 'refuse: Arcane adoption already in progress' >&2; exit 73; }
printf 'Reviewed project slug: ' >&2
read -r project
case "$project" in ''|*[!a-z0-9_-]*) echo 'invalid project slug' >&2; exit 2 ;; esac
source_root="/srv/wildstone/platform/arcane/projects/$project"
destination="/srv/wildstone/config/projects/$project"
preserved_source="/srv/wildstone/platform/arcane/adoption-sources/$project"
quarantine_root="/srv/wildstone/platform/arcane/adoption-quarantine"
allowlist="/run/wildstone/${project}.adoption-allowlist"
test -f "$source_root/compose.yaml"
test -f "$allowlist"
test ! -e "$destination"
test ! -e "$preserved_source"
repo=/srv/wildstone/config
catalog="$repo/catalog/bundled/catalog-v1.json"
known_hosts="$repo/platform/arcane/known-hosts.json"
host_id="${WILDSTONE_HOST_ID:?set the enrolled observing host ID}"
metadata="$destination/project.metadata.json"
recovery_root="/run/wildstone/arcane-adoption-$project.$$"
candidate_root="$recovery_root/candidate"
bind_baseline="$recovery_root/compose-binds.json"
arcane_compose=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml)
test -z "$(git -C "$repo" status --porcelain=v1)"
pre_head="$(git -C "$repo" rev-parse HEAD)"
pre_index="$(git -C "$repo" write-tree)"
pre_worktree="$(git -C "$repo" status --porcelain=v1 -z | sha256sum | cut -d' ' -f1)"
test "$pre_worktree" = "$(printf '' | sha256sum | cut -d' ' -f1)"
python3 platform/arcane/compose_bind_guard.py preflight --compose "$source_root/compose.yaml" --source-project-directory "$source_root" --destination-project-directory "$destination" --baseline "$bind_baseline"
install -d -o root -g root -m 0700 "$recovery_root"
adoption_phase=prepared
adoption_complete=0
writers_stopped=0
release_adoption_lock() {
  flock -u 8
  exec 8>&-
}
restart_arcane_and_verify() {
  expected_definition="$1"
  timeout 180 "${arcane_compose[@]}" up -d --wait --wait-timeout 180 arcane
  arcane_container="$("${arcane_compose[@]}" ps -q arcane)"
  test -n "$arcane_container"
  test "$(timeout 15 docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' "$arcane_container")" = healthy
  timeout 15 docker exec "$arcane_container" test -f "$expected_definition"
}
stop_arcane_and_verify() {
  timeout 120 "${arcane_compose[@]}" stop arcane
  test -z "$("${arcane_compose[@]}" ps --status running -q arcane)"
}
verify_direct_compose_running() {
  definition="$1"
  running_ids="$(docker compose -p "$project" -f "$definition" ps --status running -q)"
  test -n "$running_ids"
}
verify_recovered_ownership() {
  expected_state="$1"
  python3 platform/arcane/ownership.py status --repo "$repo" --catalog "$catalog" --known-hosts "$known_hosts" --host-id "$host_id" |
    python3 -c 'import json,sys
expected, project = sys.argv[1:]
report = json.load(sys.stdin)
matches = [item for item in report.get("projects", []) if str(item.get("name", "")).casefold() == project.casefold()]
if report.get("result") != "clean" or len(matches) != 1:
    raise SystemExit(1)
item = matches[0]
if item.get("ownership") != "custom-project" or item.get("state") != expected:
    raise SystemExit(1)' "$expected_state" "$project"
}
expected_adoption_commit() {
  candidate_head="$1"
  test "$(git -C "$repo" rev-list --parents -n 1 "$candidate_head")" = "$candidate_head $pre_head" || return 1
  test -z "$(git -C "$repo" status --porcelain=v1)" || return 1
  test "$(git -C "$repo" write-tree)" = "$(git -C "$repo" rev-parse "$candidate_head^{tree}")" || return 1
  changed="$(git -C "$repo" diff --name-only "$pre_head" "$candidate_head")"
  printf '%s\n' "$changed" | grep -Fx "projects/$project/compose.yaml" >/dev/null || return 1
  printf '%s\n' "$changed" | grep -Fx "projects/$project/project.metadata.json" >/dev/null || return 1
  while IFS= read -r changed_path; do
    case "$changed_path" in "projects/$project/"*) ;; *) return 1 ;; esac
  done <<< "$changed"
  python3 platform/arcane/ownership.py status --repo "$repo" --catalog "$catalog" --known-hosts "$known_hosts" --host-id "$host_id" >/dev/null || return 1
}
adoption_recover() {
  trigger_status=$?
  trap - ERR EXIT
  if (( adoption_complete )); then return 0; fi
  set +e
  if (( writers_stopped == 0 )); then
    echo 'adoption candidate verification failed before writer shutdown; Arcane and the local application were not stopped or mutated' >&2
    echo 'source bytes and the private candidate are preserved for review; remove only this transaction candidate after review' >&2
    release_adoption_lock
    exit "$trigger_status"
  fi
  recovery_invariants=0
  current_head="$(git -C "$repo" rev-parse HEAD)"
  test -n "$current_head" || recovery_invariants=1
  post_commit=0
  if test "$current_head" != "$pre_head"; then
    if expected_adoption_commit "$current_head"; then
      post_commit=1
    else
      stop_arcane_and_verify || true
      echo 'manual recovery required: unexpected adoption HEAD; no ownership path was moved or removed' >&2
      echo 'inspect HEAD, its parent, git status, the managed definition, preserved source, and project metadata; keep both byte sets until reviewed' >&2
      echo 'Arcane remains stopped to prevent a second writer; do not restart it while ownership is unresolved or managed/local duplicate names exist' >&2
      echo 'reacquire /run/lock/wildstone-arcane-adoption.lock, resolve to one ownership root, require ownership.py status to be clean, then use the exact platform/arcane Compose project to restart Arcane' >&2
      echo 'safe restart only after that proof: docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml up -d --wait --wait-timeout 180 arcane' >&2
      echo "git -C $repo status --short; git -C $repo show --stat --oneline HEAD" >&2
      exit 70
    fi
  fi
  if (( post_commit )); then
    test ! -e "$source_root" || recovery_invariants=1
    test -f "$preserved_source/compose.yaml" || recovery_invariants=1
    test -f "$destination/compose.yaml" || recovery_invariants=1
    test "$(git -C "$repo" rev-parse HEAD)" = "$current_head" || recovery_invariants=1
    test "$(git -C "$repo" write-tree)" = "$(git -C "$repo" rev-parse HEAD^{tree})" || recovery_invariants=1
    test -z "$(git -C "$repo" status --porcelain=v1)" || recovery_invariants=1
    verify_recovered_ownership custom || recovery_invariants=1
    if (( recovery_invariants == 0 )); then
      timeout 180 docker compose -p "$project" -f "$destination/compose.yaml" up -d --wait --wait-timeout 180 || recovery_invariants=1
      verify_direct_compose_running "$destination/compose.yaml" || recovery_invariants=1
    fi
    if (( recovery_invariants == 0 )); then
      restart_arcane_and_verify "$destination/compose.yaml" || recovery_invariants=1
    fi
  else
    if test -e "$destination"; then
      install -d -o root -g root -m 0700 "$quarantine_root"
      quarantine="$quarantine_root/$project.partial.$adoption_phase.$$"
      mv -- "$destination" "$quarantine" || recovery_invariants=1
    fi
    git -C "$repo" rm --cached -r --ignore-unmatch -- "projects/$project" || recovery_invariants=1
    test "$(git -C "$repo" rev-parse HEAD)" = "$pre_head" || recovery_invariants=1
    test "$(git -C "$repo" write-tree)" = "$pre_index" || recovery_invariants=1
    test -z "$(git -C "$repo" status --porcelain=v1)" || recovery_invariants=1
    if test -e "$preserved_source" && test ! -e "$source_root"; then
      install -d -o root -g root -m 0700 "$(dirname "$source_root")"
      mv -- "$preserved_source" "$source_root" || recovery_invariants=1
    fi
    test -f "$source_root/compose.yaml" || recovery_invariants=1
    test ! -e "$destination" || recovery_invariants=1
    test ! -e "$preserved_source" || recovery_invariants=1
    if (( recovery_invariants == 0 )); then
      timeout 180 docker compose -p "$project" -f "$source_root/compose.yaml" up -d --wait --wait-timeout 180 || recovery_invariants=1
      verify_direct_compose_running "$source_root/compose.yaml" || recovery_invariants=1
    fi
    if (( recovery_invariants == 0 )); then
      restart_arcane_and_verify "$source_root/compose.yaml" || recovery_invariants=1
    fi
  fi
  if (( recovery_invariants != 0 )); then
    stop_arcane_and_verify || true
    echo 'recovery invariants failed; Arcane remains stopped; manual recovery required and no alternate app writer was started' >&2
    echo 'preserve the recovery and quarantine bytes; while holding /run/lock/wildstone-arcane-adoption.lock, prove HEAD/index/worktree, one ownership root, clean ownership status, and one direct Compose writer before restart' >&2
    release_adoption_lock
    exit 70
  fi
  rm -r -- "$candidate_root"
  rm -f -- "$bind_baseline"
  rmdir -- "$recovery_root"
  release_adoption_lock
  exit "$trigger_status"
}
trap adoption_recover ERR EXIT
install -d -o root -g root -m 0700 "$candidate_root"
python3 platform/arcane/safe_copy.py --source "$source_root" --destination "$candidate_root" --allowlist "$allowlist"
python3 platform/arcane/compose_bind_guard.py verify --compose "$candidate_root/compose.yaml" --compose-root "$candidate_root" --project-directory "$destination" --baseline "$bind_baseline"
adoption_phase=candidate-verified
writers_stopped=1
timeout 120 "${arcane_compose[@]}" stop arcane
test -z "$("${arcane_compose[@]}" ps --status running -q arcane)"
adoption_phase=manager-stopped
timeout 120 docker compose -p "$project" -f "$source_root/compose.yaml" stop
adoption_phase=local-stopped
install -d -o root -g root -m 0700 "$destination"
python3 platform/arcane/safe_copy.py --source "$candidate_root" --destination "$destination" --allowlist "$allowlist"
python3 platform/arcane/compose_bind_guard.py verify --compose "$destination/compose.yaml" --compose-root "$destination" --project-directory "$destination" --baseline "$bind_baseline"
adoption_phase=copied
# adoption-fault-after-copy
test -f "$destination/compose.yaml"
docker compose -p "$project" -f "$destination/compose.yaml" config
python3 tools/architecture/check_compose.py
observed_sha256="$(python3 - "$destination" <<'PY'
import os, stat, sys
from pathlib import Path
sys.path.insert(0, "/srv/wildstone/platform/arcane")
from ownership import canonical_project_digest
root = Path(sys.argv[1])
files = []
for directory, names, filenames in os.walk(root, followlinks=False):
    base = Path(directory)
    for name in names:
        if (base / name).is_symlink():
            raise SystemExit("refuse: symlinked directory in adopted definition")
    for name in filenames:
        path = base / name
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise SystemExit("refuse: non-regular adopted definition")
        files.append((path.relative_to(root).as_posix(), bool(metadata.st_mode & 0o111), path.read_bytes()))
print(canonical_project_digest(files))
PY
)"
printf 'observed_sha256=%s\n' "$observed_sha256"
install -d -o root -g root -m 0700 "$(dirname "$preserved_source")"
mv -- "$source_root" "$preserved_source"
adoption_phase=source-moved
# adoption-fault-after-source-move
sudoedit "$metadata"
adoption_phase=metadata-edited
# adoption-fault-after-metadata-edit
python3 - "$metadata" "$observed_sha256" "$project" "$destination" "$known_hosts" "$host_id" <<'PY'
# arcane-adoption-metadata-validation
import json, sys
from pathlib import Path
sys.path.insert(0, "/srv/wildstone/config")
from catalog.schema import ProjectMetadata
metadata_path, expected_digest, project = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
destination, known_hosts_path, host_id = Path(sys.argv[4]).absolute(), Path(sys.argv[5]), sys.argv[6]
expected_destination = Path("/srv/wildstone/config/projects") / project
if destination != expected_destination or destination.resolve(strict=True) != expected_destination:
    raise SystemExit("refuse: adoption destination is not the canonical project path")
registry_document = json.loads(known_hosts_path.read_text(encoding="utf-8"))
if set(registry_document) != {"schema_version", "hosts"} or registry_document["schema_version"] != 1:
    raise SystemExit("refuse: invalid known-host registry")
known_hosts = registry_document["hosts"]
assigned_hosts = sorted(host for host, projects in known_hosts.items() if project in projects)
if assigned_hosts != [host_id]:
    raise SystemExit("refuse: project must be assigned exactly to the observing host")
metadata = ProjectMetadata.from_json(metadata_path.read_bytes(), destination, known_hosts)
if (
    metadata.project_name != project
    or metadata.designated_host != host_id
    or metadata.desired_configuration_sha256 != expected_digest
    or metadata.catalog is not None
):
    raise SystemExit("refuse: metadata does not match reviewed custom definition")
PY
git -C /srv/wildstone/config add -- "projects/$project"
adoption_phase=git-added
# adoption-fault-after-git-add
git -C /srv/wildstone/config diff --cached -- "projects/$project"
# adoption-precommit-validation
test "$(git -C "$repo" rev-parse HEAD)" = "$pre_head"
test -z "$(git -C "$repo" diff --name-only)"
test -z "$(git -C "$repo" ls-files --others --exclude-standard)"
seen_metadata=0
seen_compose=0
cached_count=0
while IFS= read -r -d '' cached_path; do
  cached_count=$((cached_count + 1))
  case "$cached_path" in
    "projects/$project/compose.yaml") seen_compose=1 ;;
    "projects/$project/project.metadata.json") seen_metadata=1 ;;
    "projects/$project/"*) ;;
    *) echo 'refuse: unrelated staged path appeared during adoption' >&2; false ;;
  esac
done < <(git -C "$repo" diff --cached --name-only -z)
test "$cached_count" -ge 2
test "$seen_metadata" -eq 1
test "$seen_compose" -eq 1
git -C "$repo" commit -m "ops(arcane): adopt $project" --only -- "projects/$project"
# adoption-fault-after-commit
committed_head="$(git -C "$repo" rev-parse HEAD)"
if ! expected_adoption_commit "$committed_head"; then
  echo 'manual recovery required: adoption commit verification failed before deployment' >&2
  false
fi
adoption_phase=committed
python3 platform/arcane/ownership.py status --repo /srv/wildstone/config --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json --host-id "$WILDSTONE_HOST_ID"
adoption_phase=status-verified
# adoption-fault-after-status
docker compose -p "$project" -f "$destination/compose.yaml" up -d --wait --wait-timeout 180
adoption_phase=deployed
# adoption-fault-after-deploy
docker compose -p "$project" -f "$destination/compose.yaml" ps
adoption_phase=inspected
# adoption-fault-after-ps
restart_arcane_and_verify "$destination/compose.yaml"
adoption_phase=arcane-restarted
# adoption-fault-after-arcane-restart
if ! python3 platform/arcane/ownership.py status --repo "$repo" --catalog "$catalog" --known-hosts "$known_hosts" --host-id "$host_id"; then
  stop_arcane_and_verify || true
  echo 'manual recovery required: final ownership status failed after Arcane restart; Arcane was stopped again' >&2
  false
fi
adoption_complete=1
trap - ERR EXIT
rm -r -- "$candidate_root"
rm -f -- "$bind_baseline"
rmdir -- "$recovery_root"
release_adoption_lock
```

The private editor must add the canonical managed path and the exact displayed
`observed_sha256` together; abort if final status is not `custom-project` in state `custom` and clean. Moving the stopped source outside the Arcane-local root avoids declaring
the same name under both ownership classes while preserving every source byte.
The same Compose project name makes the managed launch the only writer. Verify
every service is healthy before closing the change. Preserve the complete source
under `adoption-sources` pending a separate destructive approval; this adoption
never deletes it. The procedure records a clean pre-adoption HEAD, index tree,
and worktree before stopping anything. Before the joint commit succeeds, the
ERR/EXIT recovery trap quarantines the partial managed copy and any reviewed
metadata bytes, restores the index exactly to that recorded state,
moves the preserved source back to its exact Arcane-local path, and restarts it
directly with Compose. After the commit succeeds, ownership has changed: the
trap never removes the committed managed destination and never recreates a
duplicate Arcane-local owner. A status, deploy, or `ps` failure instead verifies
the committed HEAD/index/worktree, retains the source outside the local root,
and directly starts or retains the managed Compose project for an explicit
retry. Recovery classifies this boundary from a fresh `HEAD`, not an in-memory
flag: a changed `HEAD` is post-commit only when its sole parent is the recorded
pre-adoption `HEAD`, its clean index/worktree exactly match the commit tree, its
change set is limited to the canonical project destination, and custody
validation proves its metadata path, known-host assignment, and desired digest. Any
other `HEAD`, parent, tree, index, or worktree is manual recovery: the trap
moves or removes neither byte set, keeps Arcane stopped, and prints stable
inspection and restart-decision commands. Normal pre-commit recovery restores
and starts the local application before restarting Arcane; normal post-commit
recovery and success start or retain the managed application before restarting
Arcane. Restart verification requires Compose health and confirms from inside
the Arcane container that the single surviving definition is visible. The final
ownership status must still reject managed/local name collisions; Arcane is not
left running after an unexpected ownership state. In either normal phase every
definition byte is retained and exactly one ownership root remains.

### Deliberate reset to a reviewed commit

This explicit action accepts only a full exact object-format commit OID. The
publisher reads the historical canonical tree without checkout, writes a fixed
hash-and-mode private diff under a dedicated mode-0700 root outside Git,
transaction, Arcane, runtime, and application-data roots, and pauses for review
before publication. It then uses the same lock, journal, validation, commit, and
read-back path as every publication. It never alters persistent application
data, running application containers, Compose state, volumes, databases, or
logs. Application deployment requires separate deployment approval after the new local
reviewable child commit and ownership read-back. The ancestry checks are bounded,
point-in-time publication checks repeated through descriptor-relative reset-source
and private-session cleanup. The final ancestry observation and exact completed
namespace/commit read-back occur immediately before the journal unlink whose
parent-directory fsync linearizes completion. After that point the publisher only
closes retained descriptors: post-linearization movement by another actor is
outside its guarantee. Journal evidence is retained when pre-linearization cleanup
cannot be proved safe. These checks do not claim that any path remains immutable
after the command returns. Continue to protect these roots with host permissions
and the separate writer fence.

```bash
# catalog-deliberate-reset
set -Eeuo pipefail
umask 077
install -d -o root -g root -m 0700 /srv/wildstone/private/catalog-diffs
install -d -o root -g root -m 0700 /srv/wildstone/private/catalog-publication-transactions
printf 'Exact project slug: ' >&2; read -r project
printf 'Full reviewed commit OID: ' >&2; read -r reviewed_commit
python3 - "$project" "$reviewed_commit" "$WILDSTONE_HOST_ID" <<'PY'
import json, sys
from pathlib import Path
from catalog.publication import (
    ActionIntent, CustodyAction, GitResetSource, Publication, ResetRequest,
)
repo = Path("/srv/wildstone/config")
project, reviewed_commit, host = sys.argv[1:]
metadata = json.loads((repo / "projects" / project / "project.metadata.json").read_bytes())
known_hosts_path = repo / "platform/arcane/known-hosts.json"
known_hosts = json.loads(known_hosts_path.read_bytes())["hosts"]
intent = ActionIntent(CustodyAction.RESET, project, metadata["service_id"], host,
                      "git:" + reviewed_commit)
request = ResetRequest(
    project_name=project, service_id=metadata["service_id"], observing_host=host,
    known_hosts=known_hosts, source=GitResetSource(reviewed_commit),
    catalog_path=repo / "catalog/bundled/catalog-v1.json",
    catalog_source_root=repo, repository_root=repo,
    transaction_root=Path("/srv/wildstone/private/catalog-publication-transactions"),
    private_diff_root=Path("/srv/wildstone/private/catalog-diffs"),
    prohibited_roots=(Path("/srv/wildstone/platform/arcane"),
                      Path("/run/wildstone"), Path("/srv/wildstone/apps")),
)
publisher = Publication()
plan = publisher.prepare_reset(intent, request)
print(json.dumps({"diff_path": str(plan.diff_evidence.path),
                  "diff_sha256": plan.diff_evidence.sha256}, sort_keys=True))
if input("Type RESET after private review: ") != "RESET":
    plan.cleanup()
    raise SystemExit("reset cancelled")
result = publisher.publish_action(plan)
print(json.dumps({"commit": result.commit, "project": result.project_name,
                  "state": result.state}, sort_keys=True))
PY
```

## Encrypted backup and staged restore

Back up the complete `/srv/wildstone/platform/arcane/data` tree while Arcane is
stopped so its database is consistent. Separately retain a clean local Git
bundle containing reviewed configuration/ciphertext and an age-encrypted escrow
of `/var/lib/wildstone/custody/age.key` addressed to an independent recovery
recipient. The recovery private key stays off-host and outside all three
artifacts. Never include projected plaintext under `/run/wildstone/secrets`,
`/var/run/docker.sock`, application stack data, or Arcane-local project state in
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
stat -Lc '%U:%G %a %n' /run/wildstone/staged-secrets/current/arcane/encryption-key /run/wildstone/staged-secrets/current/arcane/initial-admin-password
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