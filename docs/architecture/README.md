# Compose-first layout and dependency contract

Status: **authoritative for new development** under
[ADR-W052](../decisions/ADR-W052-compose-first-household-platform.md).
The [legacy inventory](legacy-inventory.md) supports selective reuse during
implementation and consolidation.

## Standard deployment

Wildstone uses Ubuntu Server 24.04, Docker Engine, and Docker Compose.
Each stack has one designated host. Git holds the stack definitions
and host assignments. Arcane provides private infrastructure administration.
Wildstone owns host setup, Homarr and shared household services, curated
stacks, and recovery. Additional hosts enroll in Arcane and run their
assigned stacks independently.

The [product and installer contract](../design/compose-first-product-and-installer-contract.md)
defines the mandatory Caddy/LLDAP/Authelia/Homarr/Arcane foundation, the
`wildstone.home.arpa` default, full Arcane administration, catalog ownership,
and SOPS/age secret custody.

The published installer under `scripts/install.sh` installs the legacy
release. The Compose-first setup ships after validation.

### Arcane administrator and catalog custody boundary

`platform/arcane` owns the private Docker administration project. Its durable
state is `/srv/wildstone/platform/arcane/data`. Every durable application
project definition uses the one canonical path
`/srv/wildstone/config/projects/<project>` under local Git custody. The
[unified catalog contract](../../catalog/README.md) is authoritative for project
states, explicit publish/adopt/reset actions, publication, and recovery.

Arcane joins the external `wildstone-routing` network as `wildstone-arcane`.
Caddy is the only HTTP publisher, and Arcane publishes no host port. Arcane
mounts the direct rootful Docker socket. Arcane administration, direct socket
access, and host root are host-root equivalent authority classes; Caddy and a
socket mount flag do not reduce that authority. Arcane uses a separate local
administrator: local authentication is enabled, OIDC is disabled, and a
household Owner does not receive Arcane authority. This issue performs no live
deployment.

Arcane's canonical project bind is read-only and declares no `.git`, repository,
Git credential, private key, or repository write bind. That withholds direct
declared bind authority only, not effective host authority. The writable
rootful Docker socket is not a containment or security boundary: Arcane can ask
Docker to mount, read, or write any host path. The model requires operator trust,
and local Git remains the configuration authority.
The exact states are `managed`, `modified`, `custom`, `dirty`, and `pending`;
invalid observations take fail-closed precedence. There is no silent or
automatic reset, no managed Git write-back, no Git Sync, and
`ARCANE_AUTO_UPDATE=false`. Keep, bounded private diff, publish/adopt, and exact
deliberate reset are explicit operator decisions; adoption is never inferred.

Stopping Arcane and verifying it stopped is the required writer fence before
custody, reset, or recovery. Recovery depends on SSH and direct Compose from the
canonical project path with Arcane stopped or unavailable, not Arcane, Caddy,
Homarr, Authelia, or shared sign-in; SSH and direct Compose recovery remain
independent. Configuration Git/ciphertext, Arcane state, application data, and
independent age-key escrow have separate backup custody. Executable Arcane
credential and state procedures are in
[`platform/arcane/README.md`](../../platform/arcane/README.md); catalog
publication and project recovery are in
[`catalog/README.md`](../../catalog/README.md).

### Homarr household-hub boundary

`platform/homarr` owns the digest-pinned household hub. Its durable `/appdata`
state is `/srv/wildstone/platform/homarr/appdata`; it publishes no host port and
joins only external `wildstone-routing` as `household-hub`. Caddy's explicit
route is `wildstone.home.arpa` to `household-hub:7575`.

Homarr consumes the existing household OIDC contract and has no root, SSH,
Docker, Caddy, or Arcane authority. Homarr v2.15.0 has board-level ACLs, not
tile-level ACLs. The shared household board therefore contains no Arcane item;
a separate private administrator board grants `wildstone_owners` view access to
one URL-only Arcane tile. The shared board grants the built-in `everyone` group
view access to URL-only Jellyfin, Photos, and Recipes items. Arcane still requires
its separate local login.

For HTTPS OIDC, Caddy owns the private CA data and atomically publishes only its
mode-`0644` public root at
`/srv/wildstone/config/platform/caddy/wildstone-local-root.crt`. Homarr mounts
that one file read-only and supplies it to both Node and Homarr's explicit
trusted-certificate path; neither the CA private key nor Caddy's data tree
crosses the project boundary.

Homarr failure does not gate other explicit application routes, Arcane, SSH, or
direct Compose recovery. Secret projection remains one complete identity
generation: identity consumes only the client-secret digest while Homarr alone
mounts the matching plaintext and stable Homarr auth/encryption secrets.
Executable operation and onboarding procedures are in
[`platform/homarr/README.md`](../../platform/homarr/README.md).

### Identity project boundary

`platform/identity` owns one Compose project containing LLDAP and Authelia.
LLDAP state persists at `/srv/wildstone/platform/identity/lldap`; Authelia state
persists at `/srv/wildstone/platform/identity/authelia`. Reviewed SOPS
ciphertext remains in the host-local configuration Git repository, while the
twelve root-owned plaintext files are projected only beneath
`/run/wildstone/secrets/current/identity` and are regenerated rather than backed
up as ordinary files.

Authelia alone joins the external routing network with alias `wildstone-auth`.
Caddy remains the only household HTTP publisher. LLDAP has no Caddy route and
exposes its administrative UI only on host loopback at `127.0.0.1:17170` for
bootstrap or an operator-local SSH tunnel. Route installation remains an
installer-owned reviewed change.

The household Owner controls household OIDC group and application access only;
it does not grant root, SSH, Docker, Caddy, or Arcane authority. Direct SSH,
Compose, loopback LLDAP administration, encrypted state backups, local Git SOPS
ciphertext, and separately escrowed age custody preserve recovery without
Authelia, Homarr, Arcane, or shared sign-in. The executable procedures and
restore safety boundary are in
[`platform/identity/README.md`](../../platform/identity/README.md).

## Layout

Four roots. Each is created **by the implementation slice that first puts real code in
it** — never empty, never for symmetry.

| Root | Holds |
|---|---|
| `bootstrap/` | Primary and additional Docker host setup, including preflight and safe reruns. |
| `platform/` | Compose definitions and configuration for Arcane, Homarr, routing, and identity. |
| `catalog/` | Versioned Compose stacks, pinned images, mount and host requirements, and links to recovery procedures. |
| `recovery/` | Backup recipes, replacement-host restores, and total-site recovery. |

Tests live **next to the code they test** (for example
`platform/arcane/tests/`). A test that spans roots (a full first-install
or site-loss drill) lives in the root of the issue that owns it.

`tools/architecture/` holds the boundary checker below. It is CI tooling,
not product code.

## Dependency rules

1. **No legacy dependency.** Code under the four roots must not import,
   call, run, package or read Keystone, Wardstone (`wardstoned`,
   `wild-playbooks`), the old Console, the Statefile, the old pairing,
   publisher or management chart, or any legacy path (`deploy/ansible`,
   `packages/`, `scripts/install.sh`, …). This includes runtime
   dependencies: no calls to their services, ports, sockets or files.
2. **Reuse selectively.** Build the new capability in the new tree. As
   needed, inspect useful legacy configuration, scripts, code and tests;
   extract or move the useful parts with independent tests, removing
   legacy runtime coupling. Do not create dependencies on legacy paths.
3. **Go modules build alone.** A Go module under a new root has its own
   `go.mod`, is **not** listed in `go.work`, and must build and test with
   `GOWORK=off`. It must not `require` or `replace` a legacy module.
4. **Legacy never depends on new code.** Legacy release, installer and
   tests must not call into the new roots. The separate trees remain
   independent during development. (Checked in review, not by CI.)
5. **Upstream first.** No new daemon, custom scheduler, custom GitOps
   reconciler, controller or compatibility layer. Use standard Compose
   projects, explicit host placement, and Arcane for routine administration.
6. **Safety carries over.** No secrets or real deployment identifiers in
   the repository. No automatic disk formatting, no destructive rerun, no
   silent fallback. Keep deployment secrets outside Git and document
   independent custody and recovery of keys.

Markdown files are exempt from rule 1's text check, so a README may say
what it replaces. File **names** are still checked.

## How the rules are enforced

`tools/architecture/check_boundaries.py`, with rules in
`tools/architecture/boundaries.json`, runs in the
[`architecture`](../../.github/workflows/architecture.yml) workflow on
every pull request and push to `main`. It fails when:

- a file under a new root names a legacy component or path, or a legacy
  Go module;
- `go.work` lists a module under a new root;
- [the inventory](legacy-inventory.md) misses a top-level entry, or lists
  a path that no longer exists.

The same job runs `shellcheck` (pinned, same version and checksums as
`ci.yml`) on every `*.sh` under the new roots.

The unconditional `bootstrap preflight` job runs the standard-library unit
suite and a deterministic invalid-policy CLI smoke without probing the CI
runner. Locally, run:

```bash
python3 -m unittest discover -s bootstrap/tests -p 'test_*.py' -v
python3 -m bootstrap.preflight --policy /path/to/qualified-policy.json
```

The CLI requires `--policy`. Production uses root `/`; alternate `--root`
values redirect filesystem observations only and are restricted to controlled
test/qualification execution.
On a completed inspection stdout is exactly one compact, sorted-key,
newline-terminated JSON report with `schema_version`, aggregate `result`,
`facts`, and check-ID-sorted `findings`. Diagnostics are stderr-only. Exit `0`
means pass or warn, `1` means refuse, and `2` means invalid input/policy or no
trustworthy complete report. The command is read-only. The full strict policy
schema, safety exclusions, report fields, and scrubbed non-authoritative
example are documented in [`bootstrap/README.md`](../../bootstrap/README.md).

Run the required architecture checks locally (Docker Compose v2 is required):

```bash
python3 tools/architecture/check_boundaries.py
python3 tools/architecture/check_compose.py
python3 -m unittest discover -s bootstrap/tests -p 'test_*.py' -v
python3 -m unittest discover -s recovery/tests -p 'test_*.py' -v
# Requires pinned sops and age binaries:
python3 -m recovery.tests.real_tool_smoke
python3 -m unittest discover -s tools/architecture -p 'test_*.py' -v
git diff --check
```

A clean checkout reports zero boundary violations, zero Compose violations, all
architecture tests passing, and no whitespace errors. Every managed
`platform/` or `catalog/` project uses `compose.yaml`, a checked-in scrubbed
`compose.fixture.env`, and `compose.contract.json`; the convention and field
meanings are demonstrated in `catalog/fixtures/compose-validation/`.

### CI cost and legacy jobs

- The `architecture` job takes seconds and needs no toolchain beyond the
  runner's Python. It does not depend on any legacy job.
- **Legacy CI is unchanged.** Its jobs stay required until the code they
  test is deleted. The gitleaks secret scan covers the whole repository,
  new tree included, and moves into `architecture.yml` before `ci.yml`
  is deleted. Never drop it.
- When a root gains a toolchain (for example, Go or Docker Compose), the
  PR that adds it also adds that toolchain's checks to `architecture.yml`
  — vet/test with `GOWORK=off`, `ansible-playbook --syntax-check`,
  `docker compose config` with fixture values. No path filters on required jobs: a
  path-filtered required check never reports and blocks the PR.

## Implementation order

1. [#359](https://github.com/Wildstone-Systems/wildstone-homelab/issues/359)
   qualifies a primary host, Homarr, private Arcane access, a second host,
   and recovery of one real Compose app.
2. Qualify shared services, expand the catalog, and test independent core
   recovery. Verify Compose operations with Arcane unavailable.
3. Consolidate after validation. Preserve security and recovery outcomes
   while reviewing the legacy installer, Console, and control-plane code
   for selective reuse or retirement.
