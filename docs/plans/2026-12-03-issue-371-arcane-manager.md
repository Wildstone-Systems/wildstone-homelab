# Issue #371 Arcane Manager Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Add a private, digest-pinned Arcane Manager that is a full Docker administrator with separate local credentials, durable state, explicit stack-ownership/divergence evidence, and an independent SSH/direct-Compose recovery path.

**Architecture:** Add one `platform/arcane` Compose project. Arcane reaches the rootful engine through the directly mounted Docker socket, persists `/app/data`, scans two writable but disjoint project roots, and joins only the existing external `wildstone-routing` network as `wildstone-arcane`; Caddy remains the only HTTP publisher. A read-only standard-library ownership reporter classifies committed Wildstone projects as clean or modified without reconciling them, while Arcane-created projects remain in a separate non-Git root.

**Tech Stack:** Docker Compose v2, Arcane Manager v3.2.1 (`linux/amd64`), Python 3 standard library/unittest, SOPS/age file projection through `bootstrap.secret_custody`, the existing Caddy route contract, and isolated real Docker containers.

**Authority:** The live issue #371 body at implementation start; ADR-W052; `docs/design/compose-first-product-and-installer-contract.md`; `docs/architecture/README.md`; the existing `platform/caddy` and `platform/identity` contracts and tests. Upstream qualification is for Arcane v3.2.1, whose `linux/amd64` manager image digest is `sha256:32475495d2ce4088fa2cc19757f8b749ffd3ec8d8f14bcbc236a8bbaf88578da`.

**Non-goals and hard boundary:** This work does not deploy to a household host, mutate a live Docker engine, add an Arcane agent, enable OIDC, grant a household Owner infrastructure authority, configure Git Sync, build an automatic reconciler, or push/commit through Git. Implementation and smoke tests operate only in randomized, throwaway local Docker isolation.

---

## Decisions that must remain explicit

### Direct Docker socket posture

Use `/var/run/docker.sock` directly because issue #371 requires Arcane's supported full Docker API: project creation and deployment, container create/start/stop/remove, exec, image, network, volume, build, and mount operations. Arcane's documented socket-proxy allowlist still permits create, exec, and mounts; those capabilities can mount the host filesystem or socket and therefore recover host-level authority. A proxy can reduce accidental API surface, but it is not a privilege boundary for this full-administrator contract and introduces a second privileged availability dependency. The Compose file, README, architecture text, and tests must all state that Arcane access, the direct socket, and root on the host are equivalent authority classes. A read-only socket bind would not make Docker API calls read-only and must not be described that way.

### Authentication and publishing

Arcane uses its own local administrator account. Set `ARCANE_AUTH_LOCAL_ENABLED=true` and `ARCANE_OIDC_ENABLED=false`; do not add an Arcane client to Authelia, an LLDAP group mapping, or an identity-project secret. Bootstrap a non-household username through `ARCANE_DEFAULT_ADMIN_USERNAME` and a SOPS/age-projected `ARCANE_DEFAULT_ADMIN_PASSWORD_FILE`. Caddy publishes the explicit private route `arcane.wildstone.home.arpa` to `wildstone-arcane:3552`; Arcane publishes no host port.

### Project roots and ownership

Mount both roots at the same absolute host/container paths so relative Compose mounts resolve identically:

- `/srv/wildstone/config/projects/managed`: local-Git worktree for Wildstone-managed and explicitly adopted definitions. Arcane may edit these files, but the repository's committed definition and ownership manifest remain authoritative.
- `/srv/wildstone/platform/arcane/projects`: Arcane-local experiments and projects. This is Arcane's primary projects directory, is outside local Git, and receives no automatic Wildstone SSO, backup, upgrade, or recovery promise.

Set `ARCANE_PROJECTS_DIRECTORY=/srv/wildstone/platform/arcane/projects` and one enabled entry in `ARCANE_PROJECTS_DIRECTORIES` for `/srv/wildstone/config/projects/managed`. Mount only the managed projects subtree, not the local repository's `.git` directory. Do not configure an Arcane Git repository or Git Sync. This permits full project editing while structurally withholding Git metadata and credentials from Arcane.

### Ownership/divergence manifest

The production manifest lives in local Git at `/srv/wildstone/config/platform/arcane/ownership.json`; the public repository carries only `platform/arcane/ownership.fixture.json`. Schema version 1 has exact top-level keys `schema_version`, `managed_root`, `arcane_local_root`, and `projects`. Each managed project has exact keys `name`, `relative_path`, `designated_host`, and `baseline_sha256`.

Rules:

1. `managed_root` is repository-relative `projects/managed`; every managed `relative_path` is a canonical, nonempty, non-overlapping relative path beneath it.
2. `arcane_local_root` is the canonical absolute `/srv/wildstone/platform/arcane/projects`; it must not equal, contain, or be contained by the managed root.
3. A baseline digest is SHA-256 over a canonical sequence of every committed regular file in the project: UTF-8 relative path, executable bit, byte length, and file SHA-256, sorted by path and encoded without locale dependence. Directories are implicit. Symlinks, devices, sockets, FIFOs, duplicate/case-colliding paths, noncanonical paths, nested managed projects, and untracked ignored surprises fail closed rather than being silently omitted.
4. `wildstone-managed` is persisted ownership: an entry exists, the committed `HEAD` tree matches `baseline_sha256`, and the worktree/index are clean for the project.
5. `modified` is derived state, never a persisted ownership value: a managed entry's worktree or index has added, deleted, renamed, mode-changed, or content-changed paths relative to `HEAD`. The report names paths/statuses and digests but never file contents or environment values.
6. A committed tree that no longer matches the manifest baseline is `invalid-baseline`, not clean and not auto-adopted. Updating a project and its manifest must be one reviewed local-Git commit.
7. `arcane-local` is derived solely from residence under the disjoint Arcane-local root and absence from the managed manifest. Arcane-local files are never scanned as managed, committed, reset, or promised recovery by the reporter.
8. `platform/arcane/ownership.py status` is strictly read-only. Exit `0` means all managed projects clean; `1` means at least one modified project; `2` means invalid input, invalid baseline, unsafe filesystem object, Git failure, or ambiguous ownership. It emits one compact, sorted-key JSON object and stable redacted stderr diagnostics.
9. There is no automatic reset, checkout, commit, Git push, or Arcane Git Sync. Keep/adopt/reset are deliberate runbook procedures after a human reviews a path-only report and content diff. Reset first captures a reviewable patch, names an exact reviewed commit, and never touches persistent application data.

---

## Acceptance-to-evidence map

| Acceptance criterion | Required evidence |
| --- | --- |
| Full stack administrator fixture | Real smoke logs in with the separate local admin, discovers/imports a managed fixture, creates an Arcane-local project, deploys it, edits/redeploys it, and proves container/exec/network/volume operations through the real rootful engine. |
| Household login alone denied | Static integration tests prove OIDC is disabled and the identity project still has no Arcane client; the real route rejects synthetic household Owner credentials and grants no session before the local admin succeeds. |
| Local stack separate | Static mount/root tests plus real smoke prove Arcane creates the local fixture only beneath the Arcane-local root, leaves the temporary managed Git repository clean, and reports the project as `arcane-local`. |
| Managed edit detected and never silently reset | Real smoke edits a committed managed fixture through Arcane, receives `modified` from `ownership.py`, restarts Arcane, confirms exact edited bytes remain, confirms no Git Sync exists, and requires an explicit operator action to adopt or reset. A sabotage test proves a missing diff check fails the suite. |
| Stopping Arcane does not stop apps or direct Compose | Real smoke stops only the Arcane container, proves both fixture apps remain healthy, performs a bounded direct `docker compose ps` and restart/up operation, then restarts Arcane and verifies rediscovery. |
| Digest pin, persistence, private route, separate secrets | Rendered Compose contract, route fixture, SOPS/age runbook tests, forced Arcane recreation with state/login persistence, and the repository Compose validator. |
| Full authority is honestly documented | Compose/socket tests, direct-socket rationale tests, architecture text, and runbook contract all state root equivalence and avoid claiming the socket bind or proxy is containment. |
| No live deployment | Smoke driver accepts no production paths/hosts, uses randomized names and private temporary roots, cleanup verifies exact resources are absent, workflow uses GitHub-hosted isolation, and runbook says its commands require a separately approved deployment. |

---

### Task 1: Define the private Arcane Compose boundary

**Objective:** Render a production-shaped Arcane project with the qualified image, persistent state, direct socket, two disjoint project roots, private routing, health, and file-backed secrets.

**Files:**
- Create: `platform/arcane/compose.yaml`
- Create: `platform/arcane/compose.fixture.env`
- Create: `platform/arcane/compose.contract.json`
- Create: `platform/arcane/tests/__init__.py`
- Create: `platform/arcane/tests/test_compose.py`

**Step 1: Write one failing Compose behavior at a time**

Render with the real `docker compose config --format json`, following `platform/caddy/tests/test_compose.py` and `platform/identity/tests/test_compose.py`. Add focused tests in this order:

1. exact project name `wildstone-arcane`, one `arcane` service, `platform: linux/amd64`, and image `ghcr.io/getarcaneapp/manager:v3.2.1@sha256:32475495d2ce4088fa2cc19757f8b749ffd3ec8d8f14bcbc236a8bbaf88578da`;
2. writable persistent bind at `/app/data` with `bind.create_host_path: false`;
3. direct `/var/run/docker.sock` bind and no `DOCKER_HOST` proxy setting;
4. same-absolute-path writable binds for the managed and Arcane-local roots, each with `create_host_path: false`;
5. local root as `ARCANE_PROJECTS_DIRECTORY` and exactly one enabled managed-root JSON entry in `ARCANE_PROJECTS_DIRECTORIES`;
6. no host ports, no host networking, no `privileged`, and only the external routing network with alias `wildstone-arcane`;
7. exact health command `./arcane health --timeout 2s`, bounded intervals/retries/start period, `restart: unless-stopped`, `stop_grace_period: 15s`, and `cgroup: host`;
8. only two Compose secrets: Arcane encryption key and initial administrator password; fixture paths are `/dev/null`;
9. explicit local auth, disabled OIDC, `ARCANE_AUTO_UPDATE=false`, and no mutable plaintext credential environment;
10. no socket proxy service or image.

**Step 2: Verify each RED**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_compose.py' -k test_image_is_qualified_and_immutable -v
```

Expected: FAIL because `platform/arcane/compose.yaml` is missing or lacks the single asserted behavior. Do not batch all assertions before seeing the first meaningful failure.

**Step 3: Add the minimal Compose implementation**

Use:

- `ARCANE_APP_URL=https://arcane.wildstone.home.arpa`;
- `ARCANE_ENCRYPTION_KEY_FILE=/run/secrets/arcane_encryption_key`;
- `ARCANE_DEFAULT_ADMIN_USERNAME=${ARCANE_DEFAULT_ADMIN_USERNAME:-wildstone-operator}`;
- `ARCANE_DEFAULT_ADMIN_PASSWORD_FILE=/run/secrets/arcane_admin_password`;
- `ARCANE_AUTH_LOCAL_ENABLED=true`;
- `ARCANE_OIDC_ENABLED=false`;
- `ARCANE_AUTO_UPDATE=false`;
- `ARCANE_UPDATE_CHECK_ENABLED=false` (release notification checks are unnecessary for a digest-pinned, reviewed upgrade path);
- `ARCANE_UI_CONFIGURATION_DISABLED=true` so environment-owned safety settings cannot be toggled in the UI;
- `ARCANE_PROJECTS_DIRECTORY=/srv/wildstone/platform/arcane/projects`;
- the exact JSON for `ARCANE_PROJECTS_DIRECTORIES` containing `/srv/wildstone/config/projects/managed`;
- `PUID` and `PGID` as required non-secret fixture/production values, not hard-coded household IDs.

Do not add `read_only` or `cap_drop` until the pinned official entrypoint is proven compatible; it starts as root to prepare ownership/socket group access and then drops privileges. Do forbid `privileged`, host networking, and added capabilities. The socket itself is the explicit privileged boundary.

`compose.contract.json` declares `/app/data` persistence, both secret references, no media, and an empty `published_ports` array. `compose.fixture.env` uses scrubbed `/tmp/wildstone-arcane-fixture/...` paths and `/dev/null` secret files.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_compose.py' -v
python3 tools/architecture/check_compose.py
```

Expected: all Arcane Compose tests pass and the validator reports zero violations.

**Step 5: Commit checkpoint**

```bash
git add platform/arcane/compose.yaml platform/arcane/compose.fixture.env \
  platform/arcane/compose.contract.json platform/arcane/tests

git commit -m "feat(arcane): define private manager boundary"
```

---

### Task 2: Lock authentication, routing, and secret-custody integration

**Objective:** Prove that Caddy alone publishes Arcane, the account is independent from household identity, and both Arcane secrets use the existing SOPS/age file boundary.

**Files:**
- Create: `platform/arcane/routes.fixture.json`
- Create: `platform/arcane/tests/test_integration_contracts.py`
- Modify: `platform/arcane/compose.yaml`
- Modify: `platform/arcane/compose.contract.json`
- Read/guard without changing behavior: `platform/identity/config/configuration.yml`
- Read/guard without changing behavior: `platform/identity/homarr.oidc.fixture.json`

**Step 1: Add failing vertical contract tests**

Add one test and run it before each implementation change:

- the route fixture passes `platform/caddy/routes.py validate`;
- it contains exactly `arcane.wildstone.home.arpa -> wildstone-arcane:3552`;
- exactly one Arcane service owns the alias on the external routing network;
- Arcane has no published port, while Caddy remains the only HTTP publisher;
- `ARCANE_OIDC_ENABLED` renders as `false`, local auth renders as `true`, and no LDAP/OIDC client/role mapping variables exist;
- existing Authelia configuration still has only Homarr and the identity fixture still excludes Arcane;
- default Arcane username is not `owner`, `admin`, the LLDAP built-in account, or a value derived from the household fixture;
- secret sources resolve only through `_FILE` variables to `/run/secrets/...` and `compose.fixture.env` contains no plaintext;
- Arcane has no access to the local Git `.git` directory and declares no Git credential/sync environment.

Bound the Caddy validator subprocess and redact its diagnostics as the identity integration tests do.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_integration_contracts.py' -v
```

Expected: FAIL because the route/authority contract is absent.

**Step 3: Add the minimal route and secret contract**

The production SOPS document is `secrets/arcane.sops.json` in the host-local configuration Git repository and projects exactly:

```text
/run/wildstone/secrets/current/arcane/encryption-key
/run/wildstone/secrets/current/arcane/initial-admin-password
```

The public fixture contains paths/names only, never values. Do not add an admin API key: the real smoke should authenticate as a human administrator, and future agent credentials are a separate decision.

**Step 4: Verify GREEN and regressions**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_integration_contracts.py' -v
python3 -m unittest discover -s platform/identity/tests -p 'test_configuration.py' -v
python3 -m unittest discover -s platform/identity/tests -p 'test_integration_contracts.py' -v
python3 -m unittest discover -s platform/caddy/tests -p 'test_*.py' -v
```

Expected: the Arcane route is valid, and household identity still contains no Arcane authority.

**Step 5: Commit checkpoint**

```bash
git add platform/arcane/routes.fixture.json platform/arcane/compose.yaml \
  platform/arcane/compose.contract.json platform/arcane/tests/test_integration_contracts.py

git commit -m "feat(arcane): separate admin routing and secrets"
```

---

### Task 3: Parse and validate the ownership manifest

**Objective:** Establish strict, unambiguous Wildstone-managed and Arcane-local ownership before computing any Git divergence.

**Files:**
- Create: `platform/arcane/ownership.py`
- Create: `platform/arcane/ownership.fixture.json`
- Create: `platform/arcane/tests/test_ownership.py`

**Step 1: Write the failing manifest parser tests**

Start with a wished-for API such as `OwnershipManifest.from_json(raw, repository_root)` and add one behavior per RED/GREEN loop:

- accept one valid schema-v1 fixture;
- require exact top-level and project keys with no extension fields;
- require canonical UTF-8 names and paths, unique names, unique/case-distinct paths, and one explicit designated host;
- reject absolute, empty, dot, dot-dot, repeated-separator, NUL, backslash, and escaping project paths;
- reject overlapping/nested managed projects;
- reject managed/local roots that overlap after canonical resolution;
- require lowercase 64-hex-character baseline digests;
- reject symlinked repository/root/project path components;
- cap manifest bytes, number of projects, path length, and traversal depth;
- never include raw malformed input in an exception.

The checked-in fixture must be scrubbed (for example `primary.example.invalid`), must not identify a live household, and must carry a deterministic digest generated by the same canonical inventory helper tested next.

**Step 2: Verify focused RED**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_ownership.py' -k test_rejects_managed_path_escape -v
```

Expected: FAIL because the parser or rejection is missing.

**Step 3: Implement minimal immutable types and validation**

Use frozen dataclasses for manifest/project records and stable exception classes. Open the repository and managed-root anchors using descriptor-relative, no-follow operations where Python exposes them. Validation must occur before any Git command or project traversal.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_ownership.py' -v
```

Expected: all schema/path/ambiguity tests pass.

**Step 5: Commit checkpoint**

```bash
git add platform/arcane/ownership.py platform/arcane/ownership.fixture.json \
  platform/arcane/tests/test_ownership.py

git commit -m "feat(arcane): define stack ownership manifest"
```

---

### Task 4: Report clean, modified, invalid-baseline, and Arcane-local states

**Objective:** Detect every managed definition edit without writing, reconciling, committing, or exposing file contents.

**Files:**
- Modify: `platform/arcane/ownership.py`
- Modify: `platform/arcane/tests/test_ownership.py`

**Step 1: Add behavior tests as vertical slices**

Use real temporary Git repositories and the real `git` CLI, not mocked status output. For each case, first commit a project and matching manifest, run the focused test to see the missing-behavior failure, then add only enough implementation to pass:

1. clean committed project -> `wildstone-managed`, exit `0`;
2. tracked content edit -> `modified`, exit `1`;
3. added/untracked file -> `modified`;
4. staged edit -> `modified`;
5. deletion, rename, and executable-bit change -> `modified` with stable path/status evidence;
6. restored exact bytes -> clean again without changing Git;
7. committed project change without manifest digest update -> `invalid-baseline`, exit `2`;
8. manifest-only/uncommitted manifest edit -> invalid input, not an adopted baseline;
9. regular Arcane-local project under the local root -> `arcane-local`, never included in managed Git status;
10. same project reachable from both roots or through symlink -> exit `2`;
11. symlink/FIFO/socket/device in a managed project -> exit `2` before hashing content;
12. Git timeout, non-repository, unsafe ownership path, oversized output, invalid UTF-8 filename, or submodule -> stable redacted exit `2`;
13. filenames/status/digests may appear, but file bytes, environment values, diff hunks, credentials, and Git stderr may not;
14. repeat runs produce byte-identical compact sorted JSON.

**Step 2: Verify each RED**

Example:

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_ownership.py' \
  -k test_uncommitted_managed_edit_is_modified -v
```

Expected: FAIL specifically because the reporter classifies the edit incorrectly or has no status implementation.

**Step 3: Implement the minimal read-only reporter and CLI**

Use bounded fixed-argument Git commands with `--literal-pathspecs`, `--no-optional-locks`, `core.quotepath=false`, a minimal environment, and timeouts. Explicitly inspect `HEAD`, index, worktree, and untracked files. Do not rely on counts alone. Build the canonical committed inventory from Git objects and the working inventory from no-follow file reads; compare each to the manifest baseline and to each other.

The JSON report has exact keys `schema_version`, `result`, and `projects`. Each project record has `name`, `ownership`, `state`, `designated_host`, `relative_path`, `baseline_sha256`, `observed_sha256` (null when unsafe/unavailable), and sorted `changes`. `changes` contains only status and canonical path. Results are `clean`, `modified`, or `invalid`.

CLI:

```text
python3 platform/arcane/ownership.py status \
  --repo /srv/wildstone/config \
  --manifest /srv/wildstone/config/platform/arcane/ownership.json \
  --arcane-local-root /srv/wildstone/platform/arcane/projects
```

No command named `apply`, `sync`, `reset`, `restore`, `commit`, or `adopt` exists.

**Step 4: Verify GREEN and sabotage detection**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_ownership.py' -v
```

Then temporarily make the worktree comparison return clean, run the content-edit test and confirm it fails, restore the implementation, and rerun green. Repeat once for untracked-file detection.

**Step 5: Commit checkpoint**

```bash
git add platform/arcane/ownership.py platform/arcane/tests/test_ownership.py

git commit -m "feat(arcane): detect managed stack divergence"
```

---

### Task 5: Unit-test an isolated real-container smoke driver

**Objective:** Make the destructive qualification driver bounded, secret-safe, and incapable of targeting production before running real containers.

**Files:**
- Create: `platform/arcane/tests/real_arcane_smoke.py`
- Create: `platform/arcane/tests/test_real_arcane_smoke.py`

**Step 1: Write failing driver-boundary tests**

Following `platform/identity/tests/test_real_identity_smoke.py`, require:

- a randomized `wildstone-arcane-smoke-<16 hex>` Compose project, routing network, container names, and temporary Git/local/data roots;
- all paths beneath a fresh private temporary directory, with refusal of `/srv/wildstone`, the repository checkout, symlinked roots, `/`, or an existing nonempty caller path;
- exact labels on every helper/container and exact-name cleanup only; no global prune, broad `docker rm`, or volume deletion outside the project;
- fixed immutable image references for Arcane, Caddy, and the tiny fixture service;
- bounded subprocesses, HTTP bodies, health waits, browser/API waits, and cleanup;
- minimal environment and redacted exceptions/output; credentials enter only private mode-`0600` files/stdin, never argv or environment;
- a production-shaped base Compose plus a temporary override that changes only names/paths and test Caddy publication;
- cleanup after partial startup and after `BaseException`, followed by inspect-based proof that every exact container/network/temp root is absent;
- CLI accepts only explicit sabotage flags, never host/project/path overrides.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_real_arcane_smoke.py' -v
```

Expected: FAIL until the driver exposes the tested isolation helpers.

**Step 3: Implement only the driver scaffolding**

Generate the Arcane encryption key and administrator password at runtime. Write them to private files consumed by the production Compose secret interface. Initialize a temporary local Git repository containing `projects/managed/managed-fixture/compose.yaml` and a matching generated ownership manifest. Create an empty Arcane-local root separately.

Start a digest-pinned test Caddy on the isolated routing network with alias-backed upstream `wildstone-arcane:3552`; publish only Caddy to a Docker-assigned loopback port. Do not publish Arcane. Keep all Docker commands fixed and bounded.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_real_arcane_smoke.py' -v
```

Expected: driver unit tests pass without starting production resources.

**Step 5: Commit checkpoint**

```bash
git add platform/arcane/tests/real_arcane_smoke.py \
  platform/arcane/tests/test_real_arcane_smoke.py

git commit -m "test(arcane): bound isolated qualification driver"
```

---

### Task 6: Prove administrator authority, separation, divergence, and independence in real containers

**Objective:** Exercise every issue #371 acceptance criterion against the pinned Arcane image and a real isolated Docker engine/project filesystem.

**Files:**
- Modify: `platform/arcane/tests/real_arcane_smoke.py`
- Modify: `platform/arcane/tests/test_real_arcane_smoke.py`

**Step 1: Add one failing end-to-end probe at a time**

Use Arcane's public login and project APIs as served by the pinned image; inspect the image's served OpenAPI/schema during implementation rather than guessing payloads. Tests around request construction must validate exact endpoint, method, bounded response, same-origin route, and refusal of redirects. Where the browser is the supported public surface, use the existing digest-pinned Selenium pattern rather than private database mutation.

The real smoke must prove in this order:

1. The image manifest resolves to `linux/amd64` and the running container uses the required digest.
2. Arcane becomes healthy via `./arcane health --timeout 2s`; Caddy reaches it only through `wildstone-arcane:3552`; direct host inspection shows Arcane has no published ports.
3. Login with synthetic household Owner credentials alone receives the expected authentication denial and no cookie/token/session; there is no OIDC provider or household role mapping.
4. Login with the SOPS-interface local admin password succeeds and the principal has Arcane's administrator role.
5. Arcane discovers/imports the already committed managed fixture and can inspect, start, stop, redeploy, view logs, and run a harmless exec probe.
6. Through Arcane, create a separate local fixture project under the Arcane-local root with a pinned image, private network, named test volume, health check, and deterministic response. Deploy and edit/redeploy it. Prove the managed Git repository remains byte-for-byte clean and no local file appears beneath the managed root.
7. Query Arcane's Git repository/Sync surfaces and require zero configured repositories and zero project syncs; assert auto-update remains false through the effective settings API.
8. Edit the managed fixture's Compose file through Arcane. Run `ownership.py status` and require exit `1`, state `modified`, a path-only change, and no file contents in evidence.
9. Restart/recreate Arcane and require the exact modified managed bytes remain; status remains `modified`; the managed application remains under operator control. Arcane must not reset, commit, push, or attach Git Sync.
10. Force-recreate Arcane and prove `/app/data` persistence by successful login with the same account, stable relevant identity/database evidence, and rediscovery of both projects.
11. Stop only the Arcane container. Require both fixture applications to stay healthy and reachable. Run direct `docker compose -f <isolated managed compose> ps` and a bounded direct restart/up; prove state/volume sentinel survives.
12. Start Arcane again and require it rediscovers both projects and their runtime state without importing or rewriting definitions.
13. Cleanup removes only randomized resources and reports a compact, non-secret evidence object.

Do not call Docker through a mock. The runner's rootful Docker engine is the intended isolated fixture because the requirement is precisely full engine administration.

**Step 2: Verify each RED**

Add a probe, run the driver, and confirm its stable stage-specific failure before implementing the corresponding helper:

```bash
python3 platform/arcane/tests/real_arcane_smoke.py
```

Expected: FAIL at the newly added missing proof, with secrets and raw server bodies absent.

**Step 3: Implement the minimal real probes**

Record only non-sensitive evidence: image IDs/digests, health states, project names rooted in the random token, ownership report hashes/statuses, container IDs, and cleanup target names. Never retain cookies, bearer tokens, passwords, Compose environment values, raw logs, exec output beyond a fixed sentinel, or Arcane database contents.

For application independence, stop the Arcane service with `docker stop <exact-manager-name>` rather than `docker compose down`; the latter could remove Arcane's network and confound the assertion. Direct Compose commands target only fixture files beneath the temporary root.

**Step 4: Verify GREEN and regression bites**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_real_arcane_smoke.py' -v
python3 platform/arcane/tests/real_arcane_smoke.py
```

Then run supported sabotage modes one at a time:

- bypass the managed worktree comparison -> smoke must fail at divergence evidence;
- put the Arcane-local fixture under the managed root -> smoke must fail separation;
- configure a Git Sync or `ARCANE_AUTO_UPDATE=true` in a temporary override -> smoke must fail policy;
- make the fixture depend on the Arcane container -> smoke must fail the manager-stop independence proof;
- remove `/app/data` persistence -> smoke must fail recreation/login evidence.

Restore each sabotage and rerun green. Sabotage must never alter tracked files or production paths.

**Step 5: Commit checkpoint**

```bash
git add platform/arcane/tests

git commit -m "test(arcane): prove full admin and recovery independence"
```

---

### Task 7: Write the executable operations, ownership, and recovery runbook

**Objective:** Document safe credential custody, reviewed operation, divergence handling, and direct Compose recovery without Arcane or shared sign-in.

**Files:**
- Create: `platform/arcane/README.md`
- Create: `platform/arcane/tests/test_runbook.py`

**Step 1: Write failing runbook contract tests**

Following `platform/identity/tests/test_runbook.py`, parse shell blocks separately from prose and require exact, ordered commands for:

- entering one audited root shell and operating from `/srv/wildstone`;
- creating root-owned mode-`0700` Arcane data, Arcane-local projects, managed projects, local config, and runtime secret directories without recursive deletion;
- sealing exactly `arcane/encryption-key` and `arcane/initial-admin-password` through `bootstrap.secret_custody` stdin and projecting to mode-`0600` files;
- creating a separate `wildstone-operator` credential that is never a household Owner/LLDAP password;
- rendering/validating before `pull` and `up -d --wait --wait-timeout ...`;
- validating the route and alias before Caddy publication is installed by the future installer;
- bounded private-terminal logs and health inspection;
- backup of `/srv/wildstone/platform/arcane/data`, clean local Git ciphertext/configuration, and independent age escrow; projected plaintext and `/var/run/docker.sock` are excluded;
- direct SSH + Compose status/start/stop/recreate while Arcane, Homarr, Authelia, and Caddy may be unavailable;
- restoring Arcane state only into a staged absent/empty destination and stopping before live promotion;
- password/encryption-key rotation through a complete SOPS generation and deliberate Arcane recreation;
- full authority/root equivalence and the selected direct-socket rationale;
- automatic image updates false and no Git Sync/write-back for managed projects;
- `ownership.py status` before and after every managed edit/deploy review;
- keep, adopt, diff, and deliberate reset paths, with no automatic mutation.

Negative tests must reject broad prune, `down -v`, volume deletion, `rm -rf`, plaintext environment secrets, `git reset --hard`, `git clean`, automatic checkout/reconciliation, Git push, Arcane Git Sync setup, Arcane host-port publication, and any claim that a socket proxy contains a full administrator.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_runbook.py' -v
```

Expected: FAIL because the runbook is absent.

**Step 3: Write minimal executable procedures**

The ownership procedures must have these semantics:

- **Keep modified:** leave bytes untouched, record the `modified` report, and do not run a deployment refresh from the baseline.
- **Diff:** run path-limited `git status --short` and `git diff --no-ext-diff --` for the named managed project in a private operator terminal; do not copy diffs into CI/evidence because they may contain configuration values.
- **Adopt:** validate/render the edited project, update `baseline_sha256` with a dry/read-only inventory command, review project plus manifest together, then commit both in one local-Git commit. The status must return clean before deployment. No push is implied.
- **Reset deliberately:** first save a private review patch outside Git/runtime plaintext, resolve an exact reviewed commit, verify the project and manifest exist there, use path-limited `git restore --source=<commit> --staged --worktree -- <project> <manifest>`, rerun status/render, and create a new local rollback commit. Never use `reset --hard`, `clean`, or alter application data.
- **Arcane-local adoption:** stop the local project, copy only reviewed definition files into a new non-overlapping managed path, reject secrets/state, add a manifest entry/digest, commit both, validate clean, then deploy under one project name/writer. Preserve the source until verification; deletion is separate approval.

State that Arcane can still perform any Docker action, including hostile mounts, because the administrator is trusted as host root. Caddy provides private transport, not privilege reduction.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_runbook.py' -v
python3 tools/architecture/check_boundaries.py
```

Expected: all executable/negative runbook contracts and boundaries pass.

**Step 5: Commit checkpoint**

```bash
git add platform/arcane/README.md platform/arcane/tests/test_runbook.py

git commit -m "docs(arcane): define ownership and direct recovery"
```

---

### Task 8: Record the architecture boundary and dependency contract

**Objective:** Make Arcane's authority, roots, ownership states, and recovery independence part of the authoritative Compose-first architecture.

**Files:**
- Modify: `docs/architecture/README.md`
- Create: `platform/arcane/tests/test_architecture.py`

**Step 1: Write failing architecture contract tests**

Require the architecture document to name:

- `platform/arcane` and `/srv/wildstone/platform/arcane/data`;
- `/srv/wildstone/config/projects/managed` and `/srv/wildstone/platform/arcane/projects`;
- external `wildstone-routing`, alias `wildstone-arcane`, and Caddy-only publication;
- direct socket and host-root equivalence;
- separate local administrator, local auth enabled, OIDC disabled, and household Owner denied infrastructure authority;
- `wildstone-managed`, derived `modified`, and `arcane-local` semantics;
- local Git authority, no silent reset, no auto updates, and no managed Git write-back;
- direct SSH/Compose recovery with Arcane stopped;
- no live deployment in this issue.

Also require the existing identity boundary statement that household Owner does not grant Arcane to remain present.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_architecture.py' -v
```

Expected: FAIL because the Arcane project boundary is not yet documented.

**Step 3: Add the concise authoritative section**

Reference `platform/arcane/README.md` for executable detail. Do not duplicate the whole runbook or weaken the upstream-first/no-custom-reconciler rule.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_architecture.py' -v
python3 tools/architecture/check_boundaries.py
```

Expected: architecture tests and boundary checker pass.

**Step 5: Commit checkpoint**

```bash
git add docs/architecture/README.md platform/arcane/tests/test_architecture.py

git commit -m "docs(architecture): record Arcane authority boundary"
```

---

### Task 9: Add unconditional Arcane CI qualification

**Objective:** Require Arcane unit contracts and the real-container acceptance smoke on every PR without path filters, repository secrets, or a live runner.

**Files:**
- Create: `platform/arcane/tests/test_ci.py`
- Modify: `.github/workflows/architecture.yml`

**Step 1: Write the failing workflow contract**

Parse YAML with `yaml.BaseLoader`, following `platform/identity/tests/test_ci.py`. Require an unconditional `arcane` job that:

- runs on `ubuntu-latest`, has only `contents: read`, no environment/repository secrets, and no self-hosted labels;
- has no `if`, `paths`, or `paths-ignore` gate;
- installs the same pinned Docker Compose v2.40.3 binary/checksum as existing architecture jobs;
- runs `python3 -m unittest discover -s platform/arcane/tests -p 'test_*.py' -v`;
- runs `python3 platform/arcane/tests/real_arcane_smoke.py`;
- has a measured timeout between 15 and 45 minutes;
- does not mount `/srv/wildstone`, use SSH, deploy, push, or upload secret-bearing evidence.

Keep the existing Caddy, identity, secret-custody, boundary, and Compose jobs unchanged.

**Step 2: Verify RED**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_ci.py' -v
```

Expected: FAIL because the Arcane job is absent.

**Step 3: Add the minimal workflow job**

Install no unpinned package or third-party action. The smoke pulls only digest-pinned images and generates all credentials at runtime. It must clean up within the job even on failure and print only the compact redacted report.

**Step 4: Verify GREEN**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_ci.py' -v
python3 -m unittest discover -s platform/arcane/tests -p 'test_*.py' -v
python3 platform/arcane/tests/real_arcane_smoke.py
```

Expected: workflow contract, Arcane unit suite, and real acceptance smoke pass.

**Step 5: Commit checkpoint**

```bash
git add .github/workflows/architecture.yml platform/arcane/tests/test_ci.py

git commit -m "ci(arcane): require isolated manager qualification"
```

---

### Task 10: Run complete gates and issue-level review without deployment

**Objective:** Verify the complete repository change, map every acceptance criterion to current evidence, and stop before any live operation or GitHub action.

**Files:**
- Modify only if a test-first review fix is required: files introduced or explicitly listed in Tasks 1-9

**Step 1: Run focused Arcane gates**

```bash
python3 -m unittest discover -s platform/arcane/tests -p 'test_*.py' -v
python3 platform/arcane/tests/real_arcane_smoke.py
python3 tools/architecture/check_compose.py
python3 tools/architecture/check_boundaries.py
```

Expected: all Arcane tests pass, the real smoke prints its success report, and both architecture checks report zero violations.

**Step 2: Run cross-project regressions and custody/recovery gates**

```bash
python3 -m unittest discover -s platform/caddy/tests -p 'test_*.py' -v
python3 platform/caddy/tests/real_caddy_smoke.py
python3 -m unittest discover -s platform/identity/tests -p 'test_*.py' -v
python3 platform/identity/tests/real_identity_smoke.py
python3 -m unittest discover -s bootstrap/tests -p 'test_*.py' -v
python3 -m unittest discover -s recovery/tests -p 'test_*.py' -v
python3 -m recovery.tests.real_tool_smoke
python3 -m unittest discover -s tools/architecture -p 'test_*.py' -v
git diff --check
```

Expected: no routing/identity authority regression, custody/recovery tests pass, and no whitespace violations.

**Step 3: Run secret and generated-evidence scans**

Run the repository's pinned gitleaks v8.28.0 command from `.github/workflows/ci.yml` against `HEAD`, then run `gitleaks dir --redact --no-banner` against any retained smoke evidence directory before deleting it. Confirm no credentials, cookies, tokens, raw Arcane database, or generated private keys are tracked.

**Step 4: Review acceptance evidence programmatically**

Parse the final real-smoke JSON and require all named evidence keys for admin authority, household denial, local separation, managed modification, persistence, zero Git Syncs, disabled auto-update, manager-stop application health, direct Compose operation, rediscovery, and verified cleanup. Do not infer acceptance from log prose or a zero exit alone.

**Step 5: Independent reviews**

Run two fresh reviews in order:

1. Spec compliance against issue #371, ADR-W052, the product contract, and the acceptance-to-evidence table above.
2. Security/code-quality review focused on socket/root honesty, secret leakage, local/admin separation, unsafe filesystem traversal, Git command/path safety, silent reconciliation, smoke cleanup scope, and false-positive persistence/independence evidence.

Fix each critical or important finding through a focused failing test first, rerun the relevant real smoke, then rerun both reviews.

**Step 6: Final no-deployment checkpoint**

```bash
git status --short --branch
git diff --stat
git diff --check
```

Confirm the implementation branch contains only reviewed issue #371 files and no runtime artifacts. Stop here: do not run commands against `/srv/wildstone`, do not deploy, do not commit/push as part of this planning task, and do not touch GitHub. A future delivery step may create commits/PRs only when explicitly requested.
