# Issue #370 Identity Foundation Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Deploy digest-pinned LLDAP and Authelia with durable state, projected file secrets, an idempotent first-Owner bootstrap, an explicit Homarr OIDC contract, and management-independent recovery.

**Architecture:** Add one cohesive `platform/identity` Compose project because Authelia's supported user provider is the co-located LLDAP directory and both services share one lifecycle. Caddy remains the sole LAN HTTP publisher; Authelia joins `wildstone-routing`, while the LLDAP administrative UI is reachable only through an explicitly loopback-bound break-glass port. The Owner bootstrap is standard-library Python that validates all conflicts before mutation, marks interrupted work explicitly, reads passwords only from bounded stdin/TTY, and never grants Arcane or host administration.

**Tech Stack:** Docker Compose v2, LLDAP v0.6.3, Authelia v4.39.28, Python standard library/unittest, SOPS/age projection through `bootstrap.secret_custody`, Caddy's existing strict route manifest.

**Authority:** The live issue #370 body and thread at implementation start; ADR-W052; `docs/design/compose-first-product-and-installer-contract.md`; `docs/architecture/README.md`; `bootstrap/README.md`; `platform/caddy/README.md`. Legacy identity fixtures are reference material only and are not runtime dependencies.

**Qualified initial image pins:**

- `docker.io/lldap/lldap:v0.6.3@sha256:90b849059c42ed8f92b95624ae71e38ca137a994736c68fb25dd167f2bbc9808` (`linux/amd64`).
- `docker.io/authelia/authelia:4.39.28@sha256:a9931f4443882fcc43bc368bffd40b51ff1867045d46c8dc2e87fb2b03a32178` (`linux/amd64`).

Re-resolve and inspect both manifests during the real smoke before treating these pins as qualified evidence.

---

### Task 1: Define the Compose identity boundary

**Objective:** Add a production-shaped project whose static render proves immutable images, persistence, private networking, loopback-only LLDAP administration, health ordering, and file-backed secrets.

**Files:**
- Create: `platform/identity/compose.yaml`
- Create: `platform/identity/compose.fixture.env`
- Create: `platform/identity/compose.contract.json`
- Create: `platform/identity/tests/__init__.py`
- Create: `platform/identity/tests/test_compose.py`

**Step 1: Write one failing Compose test**

Start with a test that renders the project through the real Compose CLI and requires both pinned services, then add one behavior at a time: persistence with `create_host_path: false`, health checks, Authelia's healthy-LLDAP dependency, required secrets, intended networks, aliases, and hardening.

The test must reject:

- mutable image tags or wrong platforms;
- wildcard/LAN publications;
- Docker socket, `privileged`, host networking, added capabilities, or plaintext secret environment values;
- a routed LLDAP alias;
- missing persistent state.

**Step 2: Verify RED**

Run each new test directly, for example:

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_compose.py' -k test_images_are_immutable -v
```

Expected: FAIL because `platform/identity/compose.yaml` does not exist or lacks the asserted behavior.

**Step 3: Add minimal Compose implementation**

Required shape:

- project name `wildstone-identity`;
- LLDAP persistent `/data` bind;
- Authelia persistent `/var/lib/authelia` bind and read-only `/config` bind;
- internal `identity` network for LDAP;
- external `${WILDSTONE_ROUTING_NETWORK:-wildstone-routing}` network for Authelia only;
- alias `wildstone-auth` on the routing network;
- LLDAP HTTP published only at `127.0.0.1:${LLDAP_LOOPBACK_HTTP_PORT:-17170}` for host bootstrap and SSH-tunnel recovery;
- no LDAP host publication and no Authelia host publication;
- image-native or explicit real health checks;
- `depends_on: lldap: condition: service_healthy`;
- `read_only`, `no-new-privileges`, `cap_drop: [ALL]`, and bounded tmpfs where supported;
- top-level Compose file secrets whose fixture paths all resolve to `/dev/null`.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_compose.py' -v
python3 tools/architecture/check_compose.py
```

Expected: all identity Compose tests pass and the repository validator reports zero violations.

**Step 5: Commit**

```bash
git add platform/identity/compose.yaml platform/identity/compose.fixture.env \
  platform/identity/compose.contract.json platform/identity/tests

git commit -m "feat(identity): define LLDAP and Authelia Compose boundary"
```

---

### Task 2: Define Authelia, LLDAP, and projected-secret configuration

**Objective:** Configure LLDAP-backed authentication and a confidential Homarr authorization-code client without committing plaintext credentials.

**Files:**
- Create: `platform/identity/config/configuration.yml`
- Create: `platform/identity/homarr.oidc.fixture.json`
- Create: `platform/identity/tests/test_configuration.py`
- Modify: `platform/identity/compose.yaml`
- Modify: `platform/identity/compose.contract.json`

**Step 1: Write failing configuration tests**

Add one test at a time for:

- LLDAP's configured base DN and Authelia's LDAP base DN agreeing;
- the LDAP bind being the machine `admin` account rather than the Owner;
- Authelia's default access policy being deny;
- only the Homarr OIDC client being configured;
- exact issuer `https://auth.wildstone.home.arpa`;
- exact callback `https://wildstone.home.arpa/api/auth/callback/oidc`;
- authorization code, response type code, S256 PKCE, and scopes `openid profile email groups`;
- no Arcane client, group, role, route, or admin claim;
- no literal secret value in tracked configuration;
- every required secret being projected through a file interface.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_configuration.py' -v
```

Expected: FAIL because the configuration contract does not exist.

**Step 3: Add minimal configuration**

Use Authelia 4.39's current schema:

- `authentication_backend.ldap.implementation: lldap`;
- `address: ldap://lldap:3890`;
- local SQLite beneath `/var/lib/authelia`;
- filesystem notifier beneath persistent state;
- scalar secret values from exact `AUTHELIA_*_FILE` variables;
- OIDC `jwks` private key loaded from a mounted projected secret through Authelia's template secret filter;
- one confidential Homarr client with a tracked one-way password digest only;
- the Homarr fixture records issue #372's future plaintext client-secret path, but this identity Compose project neither declares nor mounts that plaintext secret.

The projected document paths are:

```text
identity/lldap-bind-password
identity/lldap-jwt-secret
identity/lldap-key-seed
identity/authelia-session-secret
identity/authelia-storage-encryption-key
identity/authelia-reset-password-jwt-secret
identity/authelia-oidc-hmac-secret
identity/authelia-oidc-jwks.pem
identity/homarr-oidc-client-secret-digest
```

The digest is the only value consumed by this identity project; the plaintext
client secret belongs to the future Homarr work tracked by issue #372.

The Owner password is transient user input and must never be included in this document.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_configuration.py' -v
python3 tools/architecture/check_compose.py
python3 -m unittest discover -s bootstrap/tests -p 'test_secret_custody.py' -v
```

Expected: all tests pass; no tracked plaintext secret is required.

**Step 5: Commit**

```bash
git add platform/identity

git commit -m "feat(identity): configure LDAP-backed OIDC"
```

---

### Task 3: Implement strict first-Owner input and inventory logic

**Objective:** Validate owner identity, inventory directory state, and refuse every duplicate/takeover case before mutation.

**Files:**
- Create: `platform/identity/first_owner.py`
- Create: `platform/identity/tests/test_first_owner.py`

**Step 1: Write one failing validation test at a time**

Cover:

- lowercase canonical usernames;
- case-insensitive rejection of built-in `admin`;
- conservative username and email validation;
- case-insensitive email comparison;
- invalid input causing zero HTTP or subprocess calls.

**Step 2: Verify each RED result**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_first_owner.py' -k test_reserved_admin_is_rejected -v
```

Expected: FAIL because the requested API is missing.

**Step 3: Add minimal immutable request/result types and validation**

Expose:

- `OwnerRequest(username, email, display_name)`;
- `OwnerResult(status, username, email)` where status is `created`, `already-present`, or `resumed`;
- stable exception classes/messages that never include server response bodies.

Add an injectable LLDAP client interface. Inventory users and groups before mutation and classify:

- exact completed Owner: no-op;
- exact identity marked `wildstone_bootstrap_pending`: resumable;
- same username/different email: refuse;
- same email/different username: refuse;
- exact identity with neither recognized marker: refuse takeover.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_first_owner.py' -v
```

Expected: validation and conflict tests pass.

**Step 5: Commit**

```bash
git add platform/identity/first_owner.py platform/identity/tests/test_first_owner.py

git commit -m "feat(identity): validate first Owner conflicts"
```

---

### Task 4: Implement crash-safe first-Owner creation and rerun

**Objective:** Create exactly one Owner, prove its password, mark incomplete work, resume safely, and leak no credentials.

**Files:**
- Modify: `platform/identity/first_owner.py`
- Modify: `platform/identity/tests/test_first_owner.py`

**Step 1: Add failing behavior tests vertically**

Add and run each test before its implementation:

1. Fresh creation creates one user and one pending marker.
2. The password setter targets the requested username, never built-in `admin`.
3. Password authentication is proven before Owner membership.
4. `wildstone_owners` is the final completion marker.
5. Pending marker is removed only after Owner membership is verified.
6. Exact completed rerun performs zero mutations and does not read a password.
7. Exact pending rerun resumes rather than duplicates.
8. Create failure never reports success.
9. Password-set/authentication failure never adds Owner membership.
10. Membership failure remains visibly pending.
11. GraphQL HTTP 200 responses containing `errors` fail closed.
12. A duplicate-create race triggers one bounded re-read and reconciliation.
13. Password, bind password, bearer token, authorization data, and arbitrary server responses never appear in command argv, stdout, stderr, exceptions, or reports.

**Step 2: Verify every test fails for the missing behavior**

Run the exact new test with `python3 -m unittest ... -v` and confirm the assertion fails, not test setup.

**Step 3: Implement minimal state transitions**

Use LLDAP's login and GraphQL interfaces for inventory/user/group mutation. Serialize the entire inventory-to-final-verification transition with an exclusive, nonblocking host file lock at `/run/wildstone-identity-first-owner.lock`; no separately provisioned runtime subdirectory is required. Open and retain the trusted `/run` anchor itself with `O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC`, and require it to be a root-owned directory that is not group/world writable. Open the fixed lock name relative to that descriptor with create/read-write/no-follow/close-on-exec safeguards and require a root-owned, single-link, exact mode-`0600` regular file. After acquiring `flock`, re-open and stat the fixed name relative to the retained `/run` descriptor and require its device/inode to match the locked descriptor so replacement at the open/lock boundary fails closed. Keep the anchor and locked descriptors open through final inventory verification; concurrent identical or different requests fail stably before inventory or mutation. The CLI exposes no lock-path override. This trust boundary prevents unprivileged directory/name replacement; it does not claim to defend against hostile host root, which already controls Docker and this process.

Before user creation, create a deterministic non-secret reservation group whose name is a fixed prefix plus SHA-256 of the canonical username and email. Keep it as an audit/recovery marker. Immediately re-inventory after reservation creation and require exactly the expected reservation, no foreign marker, and no Owner/pending membership before creating the user. An exact unmarked identity may transition to pending only with exactly its expected reservation and no foreign reservation; legacy pending identities remain resumable. Never store a password or token in the marker.

Reset the password through the pinned image's supported OPAQUE-aware `LLDAP_FORCE_LDAP_USER_PASS_RESET=true` startup path. A fixed `docker exec` shell reads the bounded canonical username and human password from stdin, streams the password directly into a mode-`0600` temporary file on `/tmp` tmpfs, sets only `LLDAP_LDAP_USER_DN` and `LLDAP_LDAP_USER_PASS_FILE` plus the force-reset flag, invokes `/app/lldap run --config-file /dev/null` through the image's BusyBox `timeout` with TERM plus a bounded KILL grace period, discards child output, and trap-removes the file. The inner process deadline expires before the larger host-side timeout, so host timeout remains defense in depth rather than the primary cleanup mechanism. The transition runner never receives the bind password or token. Authentication through the already-running server is the final proof because v0.6.3 intentionally exits the force-reset invocation after updating the credential.

If creation succeeds but the pending-membership mutation raises, perform exactly
one bounded fail-closed re-inventory. A committed exact singleton pending marker
means the response was lost: preserve the identity and resume. Otherwise preserve
the user and reservation and return the stable manual-recovery error; an exact
reserved rerun may add pending. Never automatically delete a user record because
LLDAP exposes no immutable row-generation identifier with which to prove that a
same-username/email row was not replaced.

Before pending removal, re-inventory and require the exact requested identity
plus exact singleton Owner and pending memberships. After removal, verify the
full completed inventory. On final mismatch, re-inventory once and restore
pending only when that fresh inventory proves the exact username/email, exact
singleton Owner, pending absent, exactly the expected reservation, and no
foreign or ambiguous state. Changed identity, failed recovery inventory, or any
unprovable state receives no mutation and returns stable manual recovery.

**Pinned force-reset qualification:** An isolated runtime probe against the
exact v0.6.3 digest created a non-admin user through GraphQL, ran the exact
force-reset `_FILE` command concurrently inside the running container, and
then authenticated that user through `/auth/simple/login`. The same digest was
also inspected to qualify `/usr/bin/timeout` as BusyBox v1.36.1, and an isolated
long-child probe proved the TERM/KILL deadline leaves no child and the EXIT trap
removes the temporary password file. All credentials were generated at runtime,
the setter's output was discarded, and cleanup removed the container and
temporary state. The force-reset process reports that the server must be
restarted and exits after the successful update; the fixed shell normalizes
that documented one-shot termination, while the subsequent login remains the
authoritative success check.

The CLI may accept only non-secret username/email/display name as options. The LLDAP endpoint must be plain HTTP to a literal loopback IP address (`127.0.0.0/8` or `::1`) with an explicit valid nonzero port; reject hostnames (including `localhost`), userinfo, query, fragment, and malformed or non-loopback addresses before network access. Proxies and redirects remain disabled. Read the human password from bounded stdin or `/dev/tty`; read the mode-`0600` bind secret from a no-follow regular file. Completed reruns must return before asking for the human password. Host-timeout cleanup is bounded and best effort: discard kill/reap exception text and always return the fixed redacted password-update error.

**Step 4: Verify GREEN and sabotage the tests**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_first_owner.py' -v
```

Temporarily reverse the completion-order guard or disable a conflict check, run the matching test, confirm it fails, restore the implementation, and rerun green.

**Step 5: Commit**

```bash
git add platform/identity/first_owner.py platform/identity/tests/test_first_owner.py

git commit -m "feat(identity): bootstrap first Owner idempotently"
```

---

### Task 5: Define Caddy and Homarr integration contracts

**Objective:** Prove that routing aliases, issuer, callback, scopes, and claims agree without deploying Homarr or weakening Caddy.

**Files:**
- Create: `platform/identity/routes.fixture.json`
- Create: `platform/identity/tests/test_integration_contracts.py`
- Modify: `platform/identity/homarr.oidc.fixture.json`

**Step 1: Write failing contract tests**

Require:

- the route fixture passes `platform/caddy/routes.py validate`;
- `auth.wildstone.home.arpa` maps exactly to `wildstone-auth:9091`;
- every routed alias is present on the external routing network;
- LLDAP is not routed;
- Homarr issuer equals the Authelia route;
- Homarr callback, client ID, scopes, claims, and group attribute match Authelia;
- no Arcane identity or route contract exists;
- projected paths are beneath `/run/wildstone/secrets/current/identity`.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_integration_contracts.py' -v
```

Expected: FAIL until fixtures agree.

**Step 3: Add the minimal fixtures**

Do not modify Caddy's schema. Caddy remains transport-only and default-deny. The installer in issue #377 will merge the explicit auth route into host-local `routes.json` and run the existing validate/check-alias/render/reload sequence.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_integration_contracts.py' -v
python3 -m unittest discover -s platform/caddy/tests -p 'test_*.py' -v
```

Expected: all integration and Caddy tests pass.

**Step 5: Commit**

```bash
git add platform/identity/routes.fixture.json \
  platform/identity/homarr.oidc.fixture.json \
  platform/identity/tests/test_integration_contracts.py

git commit -m "feat(identity): define routing and Homarr OIDC contracts"
```

---

### Task 6: Prove real health, OIDC authorization code, conflicts, and persistence

**Objective:** Exercise the pinned containers and public browser OIDC flow in an isolated Docker project with throwaway runtime-generated credentials.

**Files:**
- Create: `platform/identity/tests/real_identity_smoke.py`
- Create: `platform/identity/tests/test_real_identity_smoke.py`

**Step 1: Write failing smoke-driver unit tests**

Require bounded commands and HTTP, randomized project/network names and ports, cleanup after partial startup, redacted diagnostics, and no secret-bearing argv/evidence.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_real_identity_smoke.py' -v
```

Expected: FAIL until the driver exists.

**Step 3: Build and run the isolated real smoke**

Generate all secrets under a private temporary directory, create an isolated routing network, and start the actual project. Prove:

1. LLDAP and Authelia become healthy.
2. The first Owner is created and can authenticate.
3. Username/email conflicts refuse without another account.
4. Exact rerun changes neither identity nor password.
5. Discovery endpoints drive an authorization-code + S256 PKCE flow through a clean browser context.
6. ID token/JWKS/userinfo validation proves issuer, audience, nonce, subject, username, email, and `wildstone_owners` membership.
7. No Arcane or infrastructure-admin grant exists.
8. Forced container recreation preserves users, memberships, Authelia storage/signing state, and OIDC login.
9. With Authelia stopped, LLDAP remains reachable through its loopback break-glass listener.
10. Smoke output and retained evidence contain no credential, token, code, or private key.

If a full browser dependency is unsuitable for unconditional CI, package a pinned browser/container test dependency rather than calling private Authelia login APIs. Do not replace the public flow with mocked HTTP.

**Step 4: Verify GREEN and regression bite**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_real_identity_smoke.py' -v
python3 platform/identity/tests/real_identity_smoke.py
```

Then deliberately omit one required OIDC field or persistence mount in a temporary smoke copy, verify the smoke fails, restore it, and rerun green.

**Step 5: Commit**

```bash
git add platform/identity/tests

git commit -m "test(identity): prove real OIDC and persistence"
```

---

### Task 7: Document operation, backup, and break-glass recovery

**Objective:** Make secret custody, backup boundaries, rotation, direct Compose operation, and authority separation executable without Authelia, Homarr, or Arcane.

**Files:**
- Create: `platform/identity/README.md`
- Create: `platform/identity/tests/test_runbook.py`
- Modify: `docs/architecture/README.md`
- Modify: `docs/architecture/legacy-inventory.md`

**Step 1: Write failing runbook tests**

Require exact commands/paths for:

- sealing and projecting the `identity` SOPS document through stdin;
- restrictive state/config/runtime modes;
- Compose render, validation, start, health, recreation, and rollback;
- Owner create/rerun/conflict behavior;
- encrypted backup scope for LLDAP state, Authelia state, local Git ciphertext, and age escrow;
- SSH/direct Compose recovery;
- SSH tunnel to loopback-only LLDAP administration;
- secret reprojection and deliberate service recreation;
- explicit statement that household Owner does not grant Arcane/root/Docker administration;
- no deletion/reset command and no dependency on shared sign-in.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_runbook.py' -v
```

Expected: FAIL because the runbook is absent.

**Step 3: Write the minimal executable runbook and architecture references**

Document that the persistent backup boundaries are `/srv/wildstone/platform/identity/lldap` and `/srv/wildstone/platform/identity/authelia`; projected plaintext is regenerated from ciphertext and is not backup source material. Rotation must project a complete generation, recreate only the consuming services, verify health/OIDC, and retain the prior encrypted version until verification.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_runbook.py' -v
python3 tools/architecture/check_boundaries.py
```

Expected: tests and boundary checker pass.

**Step 5: Commit**

```bash
git add platform/identity/README.md platform/identity/tests/test_runbook.py \
  docs/architecture/README.md docs/architecture/legacy-inventory.md

git commit -m "docs(identity): add recovery and authority runbook"
```

---

### Task 8: Add unconditional CI and complete repository verification

**Objective:** Make the issue's unit and real-container evidence required on every PR without weakening existing checks.

**Files:**
- Modify: `.github/workflows/architecture.yml`

**Step 1: Write or extend a failing workflow contract test**

Require the unconditional Compose workflow to run:

- identity unit tests;
- real identity smoke;
- existing Caddy unit and real smoke tests;
- repository Compose and boundary validation;
- existing secret/recovery checks unchanged.

Do not add path filters, self-hosted runners, or new repository secrets.

**Step 2: Verify RED**

Run the workflow contract test and confirm the new required commands are missing.

**Step 3: Add the minimal workflow steps**

Install any pinned browser dependency with explicit version/checksum or use a digest-pinned test container. Preserve the existing Docker Compose installation policy and gitleaks scan. Set a realistic timeout based on measured local execution.

**Step 4: Run complete local gates**

```bash
python3 -m unittest discover -s platform/identity/tests -p 'test_*.py' -v
python3 platform/identity/tests/real_identity_smoke.py
python3 -m unittest discover -s platform/caddy/tests -p 'test_*.py' -v
python3 platform/caddy/tests/real_caddy_smoke.py
python3 -m unittest discover -s bootstrap/tests -p 'test_*.py' -v
python3 -m unittest discover -s recovery/tests -p 'test_*.py' -v
python3 -m recovery.tests.real_tool_smoke
python3 -m unittest discover -s tools/architecture -p 'test_*.py' -v
python3 tools/architecture/check_boundaries.py
python3 tools/architecture/check_compose.py
git diff --check
```

Run the pinned repository gitleaks command against tracked changes and generated smoke evidence. Expected: all gates pass, zero boundary/Compose/secret violations, clean smoke cleanup.

**Step 5: Independent review**

Run two fresh reviews in order:

1. Spec compliance against every #370 acceptance criterion and this plan.
2. Security/code quality review focused on secret leakage, partial creation, conflict races, authority separation, OIDC verification, persistence, and cleanup.

Fix every critical or important finding through a test-first change and re-review.

**Step 6: Commit**

```bash
git add .github/workflows/architecture.yml platform/identity docs/architecture

git commit -m "ci(identity): require identity foundation qualification"
```

---

### Task 9: Deliver and shepherd the pull request

**Objective:** Push only verified issue #370 work, open a traceable PR, and report current-head CI honestly.

**Step 1: Final local verification**

```bash
git status --short --branch
git diff origin/main...HEAD --check
git log --oneline origin/main..HEAD
```

Confirm every changed line traces to #370 and no generated credential/evidence file is tracked.

**Step 2: Push and open the PR**

```bash
git push -u origin agent/issue-370-lldap-authelia-oidc
```

Open a PR to `main` whose body contains:

- problem and authority boundary;
- implementation summary;
- exact tests and real smoke evidence;
- backup/recovery behavior;
- exclusions: no production/LAN deployment, no Arcane grant, no Homarr deployment;
- `Closes #370`.

**Step 3: Verify PR identity**

Read back PR number, title, base/head, head SHA, files, and body. Require the remote head SHA to equal local `HEAD`.

**Step 4: Shepherd current-head review and CI**

Inspect checks and all review surfaces. Investigate findings against code, fix with regression tests, push, and resolve only after verified fixes. Treat cancelled/superseded runs separately from test failures. Never report green from an earlier head SHA.

**Step 5: Completion criteria**

Issue #370 delivery is complete only when the PR exists with the intended diff, current-head required checks pass, unresolved review threads are zero, and remaining external qualification is stated accurately. Do not deploy to the live household environment without the maintainer's explicit request.
