# Host preflight

**Current first-release scope:** `python3 -m bootstrap.install --setup` performs
basic five-service deployment, native private credential handoffs and boot-gate
installation. Personal accounts, application claims/SSO and Homarr boards/ACLs
are **PENDING**, not installation gates. This user-directed scope supersedes the
older commissioning walkthrough below. See the authoritative basic-release
section in `docs/design/compose-first-product-and-installer-contract.md` and
`bootstrap/tests/INSTALLER-VM.md`. The CLI resolves/proves the private LLDAP SSH
tunnel from the running canonical container instead of assuming a published
loopback port; preserve its technical bind credential. Account setup is manual.


`bootstrap.preflight` is the read-only, fail-closed host inspection for the
Compose-first bootstrap. It evaluates a caller-supplied JSON policy and emits
one machine-readable report. It does not install, repair, qualify, or mutate a
host.

## Run it

```bash
python3 -m bootstrap.preflight --policy /path/to/qualified-policy.json
python3 -m bootstrap.preflight --policy /path/to/qualified-policy.json --root /path/to/test-root
python3 -m unittest discover -s bootstrap/tests -p 'test_*.py' -v
```

`--policy` is required. Production execution uses the default root, `/`.
`--root` is only for controlled qualification and test execution: it redirects
filesystem observations but does not redirect host command probes. An alternate
root must exist, be a directory, be openable/traversable, and must not itself be
a symlink. Never combine an alternate root with uncontrolled production host
commands. The root is opened once with a no-follow directory descriptor. OS,
memory, cgroup, storage, and installation facts are resolved beneath that same
descriptor with no-follow component traversal; its descriptor and pathname
identity are verified again before completion. Time synchronization is determined
only by descriptor-relative, no-follow inspection of the regular
`/run/systemd/timesync/synchronized` marker beneath that root. A missing, linked,
wrong-type, changed, or unreadable marker is reported as unsynchronized and
refused; preflight never invokes `timedatectl` or D-Bus for this check. The checked-in
[`fixtures/clean-host-policy.json`](fixtures/clean-host-policy.json) is a
scrubbed schema-validation example. Its names, paths, versions, ports, byte
thresholds, IDs, and ownership values are examples, **not qualification
authority** and not approved deployment values.

## Strict policy schema

The top-level object has exactly these fields; unknown or missing fields,
duplicate JSON keys, non-finite numbers, and malformed JSON are rejected.
Every nested object is also exact: no implicit or extension fields are
accepted.

The policy input itself must be a no-follow regular file containing at most
1 MiB of strict UTF-8. Symlinks, FIFOs, sockets, devices, files initially over
the limit, and files that grow over the limit while being read are rejected.
The nonblocking bounded reader never waits for a FIFO writer.

- `schema_version`: integer `1`.
- `host`: `os_id`, `os_version_id`, and a non-empty, duplicate-free
  `architectures` string array.
- `docker`: semantic-version strings `minimum_engine_version` and
  `minimum_compose_version`.
- `network`: non-empty `dns_probe` hostname.
- `planned_ports`: array of exact `{protocol, port,
  expected_compose_project}` objects. Protocol is `tcp` or `udp`; port is
  `1..65535`; each protocol/port pair is unique.
- `storage.root_minimum_free_bytes`: non-negative integer.
- `storage.local_path`: exact `{path, minimum_free_bytes, expected_uid,
  expected_gid}` object. The path is normalized, absolute, and non-root;
  numeric values are non-negative integers.
- `storage.required_mounts`: array of exact `{path, minimum_free_bytes,
  expected_uid, expected_gid, expected_source, filesystems, access_mode}`
  objects. Sources are non-empty, filesystem allowlists are non-empty and
  duplicate-free, paths are unique, and access is `ro` or `rw`.
- `installation`: exact `{identity_path, expected_identity}` object. The
  normalized identity path must be below `storage.local_path`; the expected
  identity is non-empty.

All constants that decide host acceptance are explicit policy fields. A policy
becomes qualified only through the issue-owned VM/bare-metal qualification
process; neither module defaults nor this fixture qualify values.

A planned port is accepted as an installation rerun only when every observed
listener can be tied to the expected Compose project. Container cgroups are
verified directly. For normal bridge-mode published ports whose host listener
runs in `docker.service`, preflight uses only the local rootful Docker socket to
list running candidates and inspect their published protocol/address/port and
`com.docker.compose.project` label. Only the Ubuntu 24.04 unified-cgroup-v2
shape `0::/system.slice/docker.service` authorizes this fallback; extra or mixed
hierarchies are refused. Listener and Docker IP literals are canonicalized.
Specific addresses must match exactly within their address family, while an
`ss` `*` listener matches only Docker's unspecified `0.0.0.0` or `::` binding.
Dual-stack ownership therefore requires Docker metadata for both family
bindings when both listener sockets are observed. The complete candidate list
is validated before inspection: zero, duplicate, non-full IDs, more than 64
candidates, missing or malformed metadata, ambiguous/multiple containers,
foreign projects, and any listener with other than exactly one PID are refused.
The complete list is not truncated, so the documented command-output-size
availability limitation still applies. Process names alone are never treated
as ownership evidence; all Docker commands remain read-only, argument-array,
fixed-environment, and time-bounded probes.

## Report and exit contract

On success, stdout contains exactly one newline-terminated, compact JSON object
with sorted keys. Diagnostics go only to stderr. The report schema is:

```text
{
  "schema_version": 1,
  "result": "pass" | "warn" | "refuse",
  "facts": { ...stable observed host fields... },
  "findings": [
    {"check_id": "...", "status": "pass" | "warn" | "refuse", "summary": "..."}
  ]
}
```

Findings are sorted by `check_id`; `refuse` takes precedence over `warn`, which
takes precedence over `pass`. Exit status is `0` for `pass` or `warn`, `1` for
`refuse`, and `2` for invalid policy/input or when no trustworthy complete
report can be produced. The complete report is serialized before the first
stdout write, and write/flush failures return `2` without exception details.
An operating-system write can accept some bytes before reporting a later
failure, so callers must discard stdout whenever the exit status is `2`.
After a failure on the process's real stdout, the CLI redirects that process
stream to the null device so interpreter shutdown cannot reflush the failed
destination; injected streams are neither replaced nor closed. Unexpected
exception text is not exposed. Diagnostics are best effort: stderr write or
flush failure is suppressed while preserving the intended exit status, and a
failed real process stderr is redirected to the null device to prevent a
shutdown reflush. Argument errors use the same injected-stderr, return-`2`
contract.

## Safety and exclusions

The preflight only reads files and metadata and runs fixed argument-array
inspection commands with a trusted path, fixed locale, no shell, and a five
second timeout. It never writes files, creates directories, formats or mounts
storage, changes services, installs software, reads Docker credentials, or
prints command stderr. Policies must not contain secrets; diagnostics never
repeat policy contents or unexpected exception text.

This slice does **not** perform VM qualification, installation, repair,
service rollout, secret provisioning, destructive testing, or application
readiness checks.

### Bounded-output defense in depth

Identity-file reads are capped at 1 MiB and command execution is time-bounded.
Captured stdout from fixed inspection commands and the resulting listener/fact
arrays are not yet byte/count bounded. Treat that as a known defense-in-depth
limit: run only on a controlled host, retain the timeout, and add explicit
command-output/report-size caps before accepting hostile-host output as a
strong availability boundary.

## Local configuration and secret custody

`bootstrap.secret_custody` initializes the host-local Git repository and keeps
its SOPS/age identity outside that repository. The supported defaults are:

- configuration repository: `/srv/wildstone/config`;
- deployment identity: `/var/lib/wildstone/custody/age.key`; and
- projected plaintext: `/run/wildstone/secrets`.

The repository contains reviewed non-secret intent plus `*.sops.json`
ciphertext. It never contains an age private identity or projected plaintext.
Directories are created only when they hold real intent; placeholder files are
not used. Each encrypted document has the exact versioned JSON shape
`{"schema_version":1,"files":[{"path":"...","content":"..."}]}`. The
projector rejects empty documents, unsafe or duplicate paths, unknown fields,
wrong recipients, malformed ciphertext, failed MAC/decryption, and unsafe
identity permissions before changing the active runtime generation.

Generate a new identity and repository:

```bash
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets initialize
```

Import an operator-provided identity without placing it in an argument:

```bash
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets initialize \
  --import-identity /media/offline/deployment.key
```

Seal from standard input, verify all ciphertext, and project one document:

```bash
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets seal foundation < foundation-secrets.json
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets verify
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets project foundation
```

Plaintext files are mode `0600` beneath mode `0700` generation directories.
Activation atomically changes the relative `current` symlink only after the
complete generation is written and synced. A failure before the atomic switch
preserves the previous generation; a failure reported after the switch retains
the newly active generation so `current` never dangles. Compose projects consume
file-backed secrets through `current`. Rotating a value therefore requires
deliberate container recreation after projection and health verification.

An age identity grants decryption authority wherever it is copied; age does
not cryptographically bind a key to a machine. Each host therefore receives a
distinct identity, ciphertext is restricted to exactly that recipient, and the
identity is separately escrowed using the recovery procedure in
[`recovery/README.md`](../recovery/README.md).

## Approved Docker prerequisite adapter (not CLI-wired)

`bootstrap.host_packages` implements one bounded **Ubuntu 24.04 amd64** apt
acquisition path. `bootstrap.install --plan` remains the read-only scope preview;
it does not invoke this adapter, offer package approval, or claim installation.
There is no automatic package-policy default or released installer yet. A
release-owned exact-image qualification input and opt-in real VM smoke are
specified in [`tests/PREREQUISITE-VM.md`](tests/PREREQUISITE-VM.md).

### Source and version authority

The selected path follows [Docker's official Ubuntu apt instructions](https://docs.docker.com/engine/install/ubuntu/):
`https://download.docker.com/linux/ubuntu`, suite `noble`, component `stable`,
architecture `amd64`, with a dedicated `Signed-By` public key. This adapter does
**not** follow the upstream removal or convenience-script instructions. Ubuntu's
`docker.io` / `docker-compose-v2` packages are a different distribution source;
they are neither silently substituted nor replaced. A working existing local
Engine/Compose satisfying supplied preflight policy is preserved without writes.

This is a **release-maintainer API**, not an end-user setup procedure. Release
maintainers must supply a reviewed `PackagePolicy`; every field is required.
End users must never discover dependency closures, choose package pins or keys,
or construct source fingerprints themselves. The eventual released CLI must
bundle qualified inputs for its supported image/source profile and present the
resulting operation for approval. A different source/image requires maintainer
qualification, not instructions to hash the user's host until it passes. The
current scope-preview CLI does not implement this installation path.

- `qualification`: release-owned review/qualification evidence reference, not a
  self-certifying flag. Code validates presence, not the truth of that evidence.
- `key`, `key_sha256`: reviewed ASCII-armored Docker signing public key and its
  exact SHA-256. Obtain/review the real key through the official source. No key is
  downloaded or guessed by planning. Shape/hash validation is not key provenance
  or cryptographic qualification; apt performs signature verification.
- `packages`: immutable `(name, exact Debian version)` pairs for `docker-ce`,
  `docker-ce-cli`, `containerd.io`, `docker-buildx-plugin`,
  `docker-compose-plugin`, plus the **entire reviewed newly required dependency
  closure**, pinned exactly. No `latest`, wildcard, implicit dependency approval,
  removal, replacement, or upgrade of an installed dependency is supported.
- `engine_version`, `compose_version`: exact expected runtime `major.minor.patch`
  strings, independently read back, not inferred from Debian package versions.
- `apt_sources`: `(absolute source-file path, SHA-256)` pairs matching the complete
  existing `/etc/apt/sources.list` and `.list`/`.sources` files under
  `/etc/apt/sources.list.d`, excluding this adapter's dedicated source. The hashes
  cover UTF-8 contents. Release qualification must review these sources and
  the existing apt configuration/keyrings; the local administrator approves the
  resulting installation operation, not a hand-built fingerprint policy. This is not
  hostile-root/host attestation. No unrelated source is rewritten.

The adapter unit tests use deliberately synthetic package versions and a
nonfunctional public-key placeholder. **Those fixtures are not a deployable
policy.** Separate release-owned `docker-signing-key.asc` and
`docker-noble-amd64-qualification.json` supply the real official key and exact
package/source closure for the one pinned Ubuntu minimal image documented in the
VM smoke. They do not silently select packages for another host or image.
Missing packages, TLS prerequisites, repository availability or dependency pins
fail closed rather than triggering another installation method.

### Inspection, proposal, approval and execution

1. `inspect(preflight_policy)` reuses `bootstrap.preflight.run_preflight`, its
   local-rootful Docker/Compose observations and exact versions. A read-only
   `dpkg-query` supplements those observations. The result is `absent`, `existing`
   or `refuse`, with the unchanged strict preflight report. Missing Docker still
   means strict preflight refuses; it is not a fabricated pass. Package remnants,
   partial/ambiguous package state, conflicting runtimes, common runtime data or
   socket paths, and an unavailable/broken daemon are not clean absence.
2. `propose(observation, package_policy)` accepts only supported clean absence.
   It validates sources without writing files or invoking apt/network commands.
   The returned immutable plan exposes `file_writes`, `commands` (index update
   and one exact install argv), and `operation_id`. The intervening read-only apt
   simulation is exactly `("apt-get", "--simulate", *plan.commands[1][1:])`.
   Review all of these, including key/source contents and dependency pins.
3. Only after a human approves that operation, call
   `execute(plan, preflight_policy, approval=operator_confirmed_operation_id)`.
   The receipt must equal that plan's operation ID; missing/wrong receipts cause
   zero filesystem/package mutation. This API does not itself provide a human
   prompt or approve on the operator's behalf. Platform/runtime/package/source
   reinspection precedes every attempt. Changed package state or altered commands
   require review again; volatile free-space observations do not change the
   package operation. Alternate filesystem roots require a controlled injected
   command runner; they never redirect real host commands into a VM/chroot.
4. Execution creates only the dedicated public key
   `/etc/apt/keyrings/wildstone-docker.asc` and source
   `/etc/apt/sources.list.d/wildstone-docker.sources` (mode `0644`, absent parents
   created as needed). Existing identical files are reused; conflicts/symlinks
   are refused, never overwritten. Approved `apt-get update` treats any index
   acquisition error as failure. Before the single `apt-get install`, apt's
   simulation must exactly match the reviewed new package/version closure, with
   no removals, upgrades, duplicate or unreviewed packages. The install also uses
   `--no-remove --no-upgrade --no-install-recommends` and exact version pins.
5. Apt runs without a shell, with closed stdin, fixed environment/C locale and a
   300-second timeout per command; `NEEDRESTART_MODE=l` suppresses needrestart's
   automatic workload restarts. New Docker/containerd services may start through
   their normal package scripts. There is no explicit service restart, workload
   rollout, package removal, curl-to-shell, or automatic repair/fallback.
6. Fresh strict preflight and dpkg version/status readbacks gate `ready`. That
   status means only this prerequisite operation meets the supplied policies,
   not that the five foundation services/dashboard are installed. Known readback
   mismatches return `refuse`. Command failure, interruption, or untrustworthy
   completion returns `uncertain` with fresh inspection if available, never raw
   command output/exception details. No automatic retry or rollback is attempted;
   added source/key files and partial package state are retained for inspection.
   A timeout may leave descendant package work active: inspect apt/dpkg locks and
   state manually before another attempt. A partial runtime is refused, not
   removed or reinitialized. Do not run concurrent package/configuration writers.

### Adapter evidence and remaining gaps

Sequential test-first cycles exercised missing inspection, approval refusal,
policy validation, exact acquisition/readback, runtime preservation, failure
handling, changed operations, closure validation, subprocess isolation, installed
package preservation, untrustworthy readback, native dpkg names and volatile
observations. Each missing behavior was run RED before its implementation and
then GREEN; supplemental refusal/readback regression cases passed afterward.
The final package-database refusal regression first returned incorrect `ready`,
then passed after the readiness gate included inspection state.

```bash
python3 -B -m unittest bootstrap.tests.test_host_packages -v
python3 -B -m unittest discover -s bootstrap/tests -p 'test_*.py' -v
python3 -B tools/architecture/check_boundaries.py
python3 -B -m unittest discover -s tools/architecture -p 'test_*.py' -v
git diff --check
```

Recorded verification of the original adapter slice: focused adapter **19 passed**;
bootstrap **199 passed**;
architecture **56 passed**; boundary checker **0 violations**; Compose checker
**0 violations across 7 projects**; whitespace check passed.

Package execution in those unit tests is **simulated in disposable filesystem
fixtures**, not actual apt. The separate
[clean-VM prerequisite smoke](tests/PREREQUISITE-VM.md) exercises real signed apt,
exact package/runtime readback, strict preflight, refusal/rerun and reboot without
changing agent or household host packages. Its evidence is prerequisite-only;
real partial-install/interruption qualification, CLI approval wiring and all
five-service installation/release acceptance remain unproven. See the scope
preview below for the remaining install-to-dashboard work.

## Foundation scope preview (not an installer release)

```bash
python3 -B -m bootstrap.install --help
python3 -B -m bootstrap.install --plan
```

This executable first tracer prints the fixed five-service foundation scope,
logical dependency order, existing canonical Compose paths and outstanding
prerequisites. It takes no household inputs or credentials. No fixture or policy
is needed to preview scope; fictional qualification inputs remain the concern of
`bootstrap.preflight`. The preview does **not** run preflight, inspect the host,
install prerequisites, render another Compose model, or change host state.
`-B` also suppresses Python bytecode cache writes. Missing Docker is not treated
as success. Run the existing preflight separately with qualified policy when
ready to inspect a host; the example fixture is not qualification authority.

Exit `0` means only that help/scope was printed, never that installation or host
qualification succeeded. Missing `--plan`, unknown arguments, abbreviated flags,
credentials and `--apply`/`--yes` are refused with exit `2` and no plan output.
Argument diagnostics do not repeat supplied values. Do not put credentials in
arguments even when testing refusal: the operating system can expose them.
There is no approval receipt or apply path for `--plan`, including no no-op apply.
The separate bounded `--setup` increment below is not a complete installer.

The ordering is a logical prerequisite overview, not commands for deploying the
shared identity project twice. Current Compose definitions remain authoritative
for image digests, mounts, secrets and per-service dependencies. This is not yet
a host-specific executable plan. The separate guided increment below presents
real adapter plans with approval and read-back for preparation, accounts and
fresh dashboard onboarding. Release-owned prerequisite acquisition is wired;
boot integration, completed Homarr rerun compatibility and assembled archive/disposable-VM
qualification remain release work. The preview claims no usable homepage or
successful release. Recovery remains incomplete until off-host backups and a
demonstrated restore exist.

## Guided five-service setup increment (not the full installer)

For controlled qualification on Ubuntu Server 24.04 amd64 with Python 3.12+,
the standard Ubuntu apt/dpkg/keyring/HTTPS trust, an interactive local root
operator can run (from the verified extracted release root):

```bash
sudo python3 -B -m bootstrap.install --setup
# Optional: substitute a reviewed operator preflight policy, not a schema fixture.
sudo python3 -B -m bootstrap.install --setup --policy /path/to/reviewed-policy.json
```

`--setup` defaults to the release-owned
[`ubuntu-24.04-amd64-policy.json`](ubuntu-24.04-amd64-policy.json), not a fixture.
No operator package/version/source research is required. An explicit `--policy`
is parsed with the same strict no-follow/duplicate-key-refusing policy reader;
foundation storage must remain `/srv/wildstone` owned **root:root**, matching actual
foundation preparation. Caddy/Arcane durable subdirectory UID/GID is separate.
The default **10 GiB free-space guard is provisional headroom**, not a qualified
hardware minimum; CPU/RAM sizing remains unqualified.

Root and interactive-terminal checks precede acquisition. The prerequisite API
checks the supported platform/runtime before package planning; unknown, partial
or conflicting installations are refused, not repaired. Missing packages trigger
**online signed metadata/simulation in private scratch only**, not an install or
a shared apt-cache write. The wizard displays current package/tool inventory,
exact new package versions and requests, source hashes, Docker's official source
and bundled signing-key digest/destinations, and each missing tool URL, artifact
SHA-256 and `/usr/local/bin` destination. See [PREREQUISITES.md](PREREQUISITES.md)
for release-owned pins and trust limits. Keep this local inventory output private.

Before installed changes, type the **exact displayed prerequisite operation ID**.
No `--yes`, automatic approval, curl-to-shell, replacement, removal, upgrade or
implicit retry exists. A blocked upgrade/removal diff cannot be approved.
Execution rechecks the plan, installs only the approved new package closure and
hash-verified missing tools, then reads actual versions/capabilities back. Package
maintainer scripts can start Docker. Failure/uncertainty stops the wizard, preserves
state and requires a fresh inspected plan. Supported already-installed state is
shown as a read-only no-op, without an acquisition approval or writes.

Only after prerequisite readiness does **strict post-acquisition preflight** run,
followed by installed Git/SOPS/age-keygen/OpenSSL/Docker dependency checks.
A refusal never reaches foundation settings/preparation/startup.
The wizard collects ingress IPv4, nonoverlapping routing CIDR and reviewed numeric
Caddy runtime and Caddy/Arcane durable-directory ownership, then presents exact
existing adapter plans. Arcane separately runs with supported `PUID=0, PGID=0`
to consume root-owned mode-`0600` file secrets; its direct Docker socket already
confers host-root authority. The preparation plan discloses this runtime identity.
Production paths are canonical; there is no alternate-root runtime option.

Before preparation, `foundation_images` reads the four canonical Compose files
and deduplicates exactly five literal digest-pinned image references; no second
catalog or repaired reference is used. Read-only Docker inspection verifies
`linux/amd64` and repository digest availability. The displayed plan lists missing
and present images, exact pull argv, source-byte hashes and the operation ID.
Missing images require typing that **exact image operation ID**. Approval covers
registry network downloads and Docker disk-cache growth (unknown size, shared
layers may be reused), not service startup. Source bytes and missing state are
revalidated before effects; only missing exact references are pulled with
`--platform linux/amd64` (900-second command limit; inspection: 30 seconds), then
each digest/platform is read back. Existing images/containers are preserved;
there is no prune, reset, tag fallback, hidden startup pull or automatic retry.
All-present state needs no download approval. Interrupted/failed downloads may
leave cached images/layers; verified earlier acquisitions remain reported even
if later preparation is declined. Inspect a new plan before retrying.

After prerequisite and image acquisition, seven separate, exact confirmations
gate the existing APIs (boot installation is optional):

1. `prepare`: display `foundation.plan`, invoke `foundation.prepare`, then
   `foundation.verify`. Configure all projects and complete secret generation/
   projection; the pinned private-PTY Authelia digest helper may run. No foundation
   service starts yet. Preserve exact state and refuse conflicting edits. The plan
   also discloses the installer receipt: `/srv/wildstone/.installation.json`,
   root:root, mode `0600`, `identity=wildstone-foundation-v1` under the default
   profile. Only a root observed absent before preparation can receive a new
   receipt, **after approved preparation and successful foundation verification**.
   Complete fsynced bytes are atomically published without replacement and read
   back; exact existing receipts retain their bytes/inode/mtime. Foreign, linked,
   malformed or permission/ownership-conflicting receipts are never repaired.
   The receipt is installer metadata, not user data. An interrupted preparation
   that created a root but never published its verified receipt is intentionally
   refused on rerun for manual diagnosis, not silently adopted.
2. `start`: `foundation.start` creates/verifies routing, starts LLDAP → Caddy →
   Authelia without recreation, verifies health, exports only the public Caddy
   root and verifies trusted issuer discovery/JWKS. Require its successful receipt.
3. `create-owner`: delegate nonsecret username/email/display name to the existing
   first-Owner CLI. Only that workflow prompts privately through `/dev/tty` when
   needed. Exact existing accounts do not reset passwords; pending/conflicting
   accounts use its existing recovery rules. The wizard never receives or retains
   that password. Household Owner does not confer Arcane/root authority.
4. `start-arcane`: display the exact `foundation.arcane_plan`, then call
   `foundation.start_arcane`. Its prepared-generation-bound approval covers only
   the already-local pinned image, conflict checks, no-pull/no-recreate startup,
   health and trusted HTTPS public local-auth/OIDC settings readback. Arcane has
   **host-root-equivalent Docker socket authority**, not containment; household
   Owner and its separate local administrator remain distinct. This gate reads
   only public settings (no login/session writes), never resets credentials. Require `operator-first-sign-in-pending`
   with the canonical Arcane route before proceeding.
5. `start-homarr`: display the exact `foundation.homarr_plan` (image, project,
   current-secret/public-CA binding and startup-only effects), then call
   `foundation.start_homarr`. No implicit image pull, recreation, login or
   onboarding. Require `homarr-available-unonboarded`, its canonical route and all
   negative dashboard/authentication/onboarding/client/reboot assertions. This
   means this operation verified availability only, **not** that the remote
   database is fresh. Freshness is checked by the onboarding API after approval.
6. `onboard-homarr`: reverify canonical foundation configuration and derive route
   origins from its actual Caddy manifest, bound to this run's successful identity,
   Arcane and Homarr operations. Display the fresh board/ACL/app-link plan and
   private evidence location before asking approval. Create a private empty
   household board (everyone view, no administrator links) and private
   administration board (wildstone_owners view, inherited Owner administration,
   no ordinary-user grant), containing only URL links to the installed Arcane and
   Authelia routes. No catalog links or integrations are invented. Arcane retains
   its independent local login; LLDAP administration stays loopback/SSH-only.
7. Optional `install-boot`, only after successful onboarding: present
   `boot_install.plan` from the actual extracted manifest, then copy its verified
   public closure into `/opt/wildstone/releases/<version>-<manifest-sha256>`, with
   root:root directories `0755` and files `0644`. Render only the fixed unit's
   release path, verify the graph offline, and enable only the required Docker
   oneshot dependency using offline `systemctl --root --no-reload`. Exact file,
   dependency and graph readback is **not cold-boot qualification**. No live manager
   reload, secret reprojection, Docker restart or reboot occurs. Preserve every
   unexpected collision; exact existing copies are reused. A checkout without
   manifest/checksums reports an incomplete step, not installation. The packaging
   owner still must add `boot_install.py` to the builder's explicit closure and
   requalify extraction; this is not yet a shipped release command. See
   [BOOT.md](BOOT.md) for the callable helper, interruption/upgrade limits and
   mandatory independent recovery. Completed Homarr rerun remains unsupported;
   the callable helper is separate from replaying onboarding.

Only after onboarding approval, prepare
`/var/lib/wildstone/homarr-onboarding` mode **0700**, outside configuration Git,
and use `receipt.json` mode **0600** within it. Existing unsafe directories are
refused, not repaired; creation permissions remain exact under restrictive umask.
Sync the containing directory before remote operations so pending evidence can
remain durable. The receipt stores pending/complete state and a digest, not raw
API documents, passwords, cookies or tokens. Preserve it with private recovery
metadata; do not delete it to force a retry.

The platform modules load through the existing file-based dynamic module seam,
not Python's standard-library `platform` namespace. One private `Session` supplies
both `fetch` and `authenticate` to the actual `Onboarding` adapter. The adapter
checks fresh onboarding, records pending evidence, claims onboarding and creates
the initial external Owner group **before** the Session's private controlling-TTY
password prompt. This is a new transient login prompt, never reuse of the earlier
first-account password. Expected Owner identity, administrator membership,
boards, exact URL links and ACLs must read back successfully before `complete`.
Cookies remain in memory and are cleared on session exit, including failures.
No passwords are accepted from argv/environment or stored by the wizard.

Only actual `complete` onboarding readback prints **Verified dashboard URL**.
That verifies server-side Owner/board/link/ACL state, not a client's DNS or CA
trust. The summary distinguishes not-started, availability-only and verified
onboarding. Missing/nonexact/declined/EOF approval invokes no operation for that
stage; previously approved state remains. Failure/unknown outcomes are redacted,
preserve verified earlier stages and never trigger rollback, reset or replay.

Both pending and completed onboarding receipts refuse **before onboarding HTTP
or password input**. Pinned Homarr v2.15.0 board GETs can repair layouts, so safe
completed-state rerun verification remains unsupported; refusal is not successful
idempotency. Earlier explicitly approved service availability/login stages may
still execute on a CLI rerun. Inspect [Homarr recovery procedures](../platform/homarr/README.md)
and private evidence after interruption; never remove receipts or automatically
retry an ambiguous write.

Exit `0`: help/preview, acquisition decline, or cancellation before installed mutation. Exit `1`: refusal or
failed/uncertain execution. Exit `2`: invalid arguments or missing terminal/root
authority. Exit `3`: approved partial work left in place, **including successful
five-service and dashboard server-side readback**, because full release gates
remain. `--plan` still performs no inspection, package/file/network/account/
container effects and no approval recording.

Outstanding release gates: actual release-owned prerequisite acquisition through
the assembled fresh CLI; boot-helper payload integration and actual cold-boot behavior/order;
exact-head archive closure and extracted entrypoint qualification; assembled
clean-VM archive install, real LLDAP→Authelia→Homarr Owner login and independent
Arcane native first-sign-in handoff; real ordinary-user denial, interruption/resume and completed-rerun
compatibility; published artifact/checksum readback and operator trial. All real
VM/Docker/package/live-auth qualification is separate from the fake-only CLI tests.
No source-only fake test substitutes for those gates.

On clients, point `wildstone.home.arpa`, `auth.wildstone.home.arpa` and
`arcane.wildstone.home.arpa` to the reviewed ingress and trust only the exported
public `/srv/wildstone/config/platform/caddy/wildstone-local-root.crt`. Never
export Caddy private keys. Recovery remains incomplete until independent age-key
escrow, off-host backup and demonstrated restore. SSH/direct Compose stay
independent; stop Arcane and verify it stopped before custody/reset/restore.

Inspected fake-only verification (no broad bootstrap discovery):

```bash
python3 -B -m unittest bootstrap.tests.test_install bootstrap.tests.test_install_homarr bootstrap.tests.test_foundation_homarr -v
python3 -B -m unittest discover -s platform/homarr/tests -p test_onboarding.py -v
python3 -B -m unittest discover -s platform/homarr/tests -p test_session.py -v
python3 -B tools/architecture/check_boundaries.py
git diff --check
```

These tests use fake crypto/custody/runtime/HTTP and private disposable files,
with escaped process/socket boundaries guarded. Fixture-local Git is real.
They exercise actual startup APIs, actual Onboarding with Session.fetch and
Session.authenticate sharing cookies over fake HTTP, approval/refusal/EOF,
malformed readiness/routes, private permissions/durability, pending/completed
receipt refusal, ambiguous-write preservation and private-value redaction.
They are not evidence of real service deployment or full release qualification.
Arcane uses its pinned native random-password/forced-first-change flow. The installer
offers an explicit private controlling-TTY reveal after setup; no password is
printed to stdout/stderr. See `platform/arcane/README.md` for source proof and
private retrieval. Administrator first sign-in remains pending, not authenticated
readiness. Boot projects only the stable Arcane encryption key, never a bootstrap password.
