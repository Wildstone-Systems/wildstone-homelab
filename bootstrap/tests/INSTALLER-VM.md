# Fresh release-archive VM acceptance

## User-directed basic first release (supersedes commissioning gates)

The first installer now deploys the five healthy foundation services and private
routes, technical secret custody, native credential handoffs, and the mandatory
boot gate. It does **not** enroll a personal LLDAP Owner, claim Homarr, authenticate
an application session, or write groups/boards/links/ACLs. Those older full
commissioning criteria below are historical/future work, not basic-release gates.
`BASIC-DEPLOYMENT-READY` means account setup is **PENDING**, not a commissioned
household dashboard or complete recovery. Existing accounts/state are preserved.

The operator uses the CLI's runtime-resolved, verified private LLDAP SSH tunnel
(replace `SSH_USER` with the actual host login), then opens local
`http://127.0.0.1:17170` as technical `admin`. The destination is the inspected
canonical internal-bridge address, not an assumed published loopback port; Engine
29 may suppress that publication. No public/LAN LLDAP route is created. Re-run
read-only endpoint discovery if the container/address changes. Preserve the
technical bind credential: changing it independently breaks Authelia's LDAP bind.
Create the personal account and intended household group separately, then use
Homarr's native first-run OIDC setup at `https://wildstone.home.arpa`. Arcane stays
at its separate private URL/local username and requires native first-password
change. No automated application login is required by basic deployment.

Technical passwords are offered only after explicit confirmation on a foreground
controlling `/dev/tty` in a private, nonrecorded SSH/console. No secret is printed
to captured stdout/stderr; noninteractive display refuses, and private terminal
retrieval commands are provided. DNS/public-CA client trust, personal account
setup, full commissioning, off-host recovery/escrow and tested restores remain
explicit operator work. Optional Owner/onboarding utilities/tests are retained;
the public `--setup` sequence does not invoke them.

Fresh basic acceptance uses no fixture personal account or password, performs no
application login/claim/ACL writes, and verifies health/private routes and native
credential privacy plus exact boot gate and durable secret preservation across
one reboot. Failure evidence is gathered before owned cleanup: closed CLI stage,
Docker health timing/exit codes, closed log categories, direct in-container
live/ready body semantics, and separate trusted Caddy HTTPS observations. Raw
bodies, session data, credentials and logs are not exported.


This opt-in harness exercises **the extracted `bootstrap.install --setup` CLI**,
not a collection of manual foundation calls. It accepts an already built archive
and its exact external checksum sidecar. Build from an immutable commit snapshot
first; do not build from a concurrently edited worktree. This harness never builds
an artifact or treats a skipped test, baseline boot, or mocked readback as acceptance.

## Manual hosted development, candidate and published modes

The existing `e2e` workflow remains manual and hosted. Default dispatch still
selects the legacy smoke/engine jobs. `installer_only=true` alone preserves the
exact-checkout development archive test. It does not publish or qualify a release.
The installer job retains the same private scratch, resource/KVM preflight,
150-minute limit, unchanged five-service health/TLS checks, boot installation,
one reboot and identity-checked owned cleanup. No existing host/VM or host Docker
daemon is an acceptance target.

Alpha selection requires explicit `installer_only=true` plus a numeric
`foundation_tag` such as `foundation-v0.1.0-alpha.1`. Create the actual immutable
tag only **after the release code is merged to main**; never use a source-branch
commit or fabricate an actual tag to exercise unit tests. Dispatch at that tag
(`gh workflow run e2e.yml --ref foundation-v0.1.0-alpha.1 ...`). The workflow
fetches complete history, the exact tag and current `origin/main`, then requires
the peeled tag to equal the dispatched `GITHUB_SHA`/checkout and be an ancestor
of current merged main. A private source clone prepares the builder's local main
ref without moving the checkout. The driver comes from that exact source snapshot.

1. **Candidate:** `published_mode=false` (default), blank
   `accepted_candidate_sha256`. Build explicitly with `--mode foundation-alpha`,
   exact tag and full source commit; run the extracted harness with `--require-kvm
   --tag ... --expected-commit ...`. Only full PASS at `one-reboot` with verified
   reboot **and cleanup**, and a successful job, permits the
   `foundation-candidate-<run-id>-<attempt>` artifact. It contains only the public
   archive and exact sidecar plus closed report/provenance, never guest state,
   private keys, raw logs or whole scratch. The candidate assets expire after
   seven days; the maintainer must retrieve and verify them before publication.
2. **Manual publication:** retrieve those accepted assets, read back the exact
   archive/sidecar hashes, identity and run/attempt provenance. Publish the **same bytes**
   using the existing maintainer GitHub CLI with explicit `--prerelease
   --latest=false` for this foundation tag. No publisher workflow, automatic
   release creation, contents-write permission or new secret is introduced.
   Leave the legacy `v*` pipeline and `v0.1.13-alpha` latest selection untouched.
   Do not rebuild, retag, clobber or replace assets; failure requires a new alpha.
3. **Published:** dispatch the same tag again with `published_mode=true` and
   `accepted_candidate_sha256=<the accepted candidate archive's 64 lowercase hex>`.
   The download-only step uses the existing read-scoped token in its environment,
   never argv or a credential file. It verifies exact release tag, nondraft
   prerelease state, legacy latest selection and exactly named archive/sidecar
   assets; only those two names are downloaded into fresh private scratch.
   No builder branch executes and no local substitute is permitted. The harness
   also receives `--expected-archive-sha256` and compares the downloaded identity
   and digest before VM effects, then runs the complete fresh KVM/reboot path.
4. **Persistent readback record:** download the sanitized
   `installer-acceptance-<run-id>-<attempt>` evidence. Compare candidate and
   published `report.json`/`provenance.json`: exact product/tag/version/source,
   actual archive digest equal to the accepted candidate digest, exact sidecar
   digest, driver/source provenance, accelerator, full PASS, reboot/cleanup and
   both run/attempt URLs. Published `release-selection.json` records the explicit
   prerelease tag and the still-legacy latest tag. Attach a bounded reviewed
   verification record under a **new unique asset name** using the maintainer's
   CLI, then read it back; never overwrite an existing record. Only afterward
   provide the pinned download/checksum/extract/plan/setup instructions in
   [OPERATOR.md](../OPERATOR.md) as ready to test.

The always-run export filters unknown fields, including nested guest state, and
refuses unknown verdict/stage/identity/digest values. Valid failures retain only
closed sanitized evidence; no report is a preparation/preflight/interruption
result, not acceptance. Public candidate assets are never retained on a failed
job, failed reboot, failed cleanup or a published/development run. Hashes are not
signatures. These controls assume the trusted maintainer/repository and hosted
runner/toolchain; they are not generic artifact attestations.

Offline tests execute embedded scripts with disposable Git histories, a real
builder over a fixture tag, fake download CLI and fake harness argv capture.
They include shell parsing and optional complete PyYAML parsing; they are
**not release acceptance**. No actual foundation tag, hosted dispatch, publication
or accelerated guest run has been performed by this source-only workflow change.
Manual accounts, native Homarr onboarding, client DNS/trust, upgrades/adoption,
custom boards/ACLs and off-host recovery remain outside this basic alpha.

## Scope and resources

Only one newly owned QEMU guest is created per invocation: one vCPU, 3 GiB RAM,
a 24 GiB thin qcow2 disk, and a loopback-only SSH forward. The aggregate operation
budget is 7200 seconds, including 45 seconds reserved for cleanup; QEMU CPU,
address-space (8 GiB virtual, not guest RAM), file-size, process and descriptor
limits remain bounded. At least
28 GiB host scratch headroom is required. The installer keeps its normal 10 GiB
free-space policy. The larger disk/resource profile is local to this harness;
no catalog helper limit is changed.

The harness reuses the existing catalog/prerequisite qualification's verified
image cache, retained descriptors, directory leases, QEMU-owned SSH listener and
host-key pinning, bounded subprocesses and stop/reap/identity-checked cleanup.
It has no target-host option. It does not access a shared Docker daemon, install
host packages, contact a household host, use a preexisting VM, or reset anything.

Pinned official **Ubuntu Server 24.04 amd64 cloud image**, not the older minimal
qualification image:

- URL: `https://cloud-images.ubuntu.com/releases/noble/release-20261213/ubuntu-24.04-server-cloudimg-amd64.img`
- SHA-256: `ce8aacfc51dca2628edf87901336f21d0443bb9961d8523e727f33d76c2c77e2`
- The dated directory's `SHA256SUMS.gpg` verified using the installed Ubuntu cloud
  image keyring. `gpgv` returned 0 and identified signer
  `D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81` (UEC Image Automatic Signing Key).

Cloud-init configures only the ephemeral SSH account/key and disables package
update/upgrade. It has **no packages or runcmd bootstrap**. It does not install
Git, Docker, SOPS, age or container images. The actual guest dpkg status is retained
privately in the guest, never manufactured or reconstructed for apt. The official
server image already contains Git; the baseline reports this observation honestly.
The CLI uses its normal default prerequisite profile and current signed apt sources,
with no snapshot sources, custom policy, manually acquired tools or manual pulls.

## Running

Host prerequisites: Python standard library, QEMU tools and the ordinary OpenSSH
client utilities used by `PREREQUISITE-VM.md`. Use an existing private `TMPDIR`.
For required-KVM acceptance, the invoking user must have usable `/dev/kvm` and
QEMU must support KVM/host CPU. At least 28 GiB scratch headroom is still required.
From the repository root, after obtaining the new exact archive, explicitly require
KVM for the next accelerated qualification (this command is manual, not a claim
that a hosted-runner job or successful acceptance exists):

```bash
WILDSTONE_INSTALLER_VM=1 python3 -B -m bootstrap.tests.real_installer_smoke \
  --require-kvm \
  --archive /absolute/path/to/wildstone-development-VERSION.tar.gz \
  --checksum /absolute/path/to/wildstone-development-VERSION.tar.gz.sha256 \
  --output "${TMPDIR:?}/installer-acceptance-UNIQUE"
```

`--require-kvm` selects exactly `-machine accel=kvm,usb=off -cpu host`; there is
no accelerator list, retry, or TCG fallback. Development mode checks KVM before
reading the archive; alpha mode first validates the archive's expected release
identity and digest. In both modes, before creating output/cache/disks or
launching a subprocess, it opens `/dev/kvm`, verifies
KVM API version 12 and tests permission to create an empty kernel VM, closing
both descriptors immediately (no memory, vCPUs or guest execution). Missing or
denied KVM, incompatible API, or refused VM creation fails closed with
`required KVM unavailable or unusable`; no output report/directory is created.
A later QEMU startup failure remains FAIL and uses the existing owned cleanup.
The report `accelerator` records the selected exclusive accelerator, not a claim
that boot/installation succeeded; interpret it together with status/stage.

Omitting `--require-kvm` preserves the original explicit TCG/`-cpu max` behavior,
even when KVM is available; it performs no KVM probe. Add `--require-kvm` to the
baseline-only command below to test the accelerated baseline, but a baseline is
never full installation acceptance. No health/TLS/timeout gate is relaxed.

Inputs must be bounded, single-link regular files with no symlink path components.
The sidecar must name the **original archive filename** exactly. Host-side bytes
are verified and snapshotted before starting QEMU; the guest verifies the same
SHA-256 **before extraction**, rejects traversal/links/duplicate members, and
runs only that extracted runtime under Python isolated mode with bytecode writes
disabled. The driver is independently snapshotted and hashed per attempt.

A cheap acquisition/boot/baseline check is available, but explicitly is **not**
installation acceptance:

```bash
WILDSTONE_INSTALLER_VM=1 python3 -B -m bootstrap.tests.real_installer_smoke \
  --baseline-only --output "${TMPDIR:?}/installer-baseline-UNIQUE"
```

Offline contracts, without QEMU/container/application execution:

```bash
python3 -B -m unittest bootstrap.tests.test_real_installer_smoke -v
```

## Approvals and credentials

The opt-in authorizes these fixed disposable-guest operations, including one
reboot. The approval driver recognizes only reviewed exact prompts and sends the
CLI's exact current prerequisite/image operation IDs and separate preparation,
service and boot tokens. Personal Owner/onboarding prompts are not part of the
basic-install path. Unknown or repeated prompts refuse;
there is no wildcard yes-to-all. Reports record each public approval value and
its event name, never a password.

The CLI has a real private controlling PTY with nonzero terminal dimensions.
No personal Owner credentials are generated or supplied for basic acceptance.
Technical bootstrap credentials stay in private guest custody; the acceptance
driver does not request their display. The driver skips the explicit Arcane TTY reveal
(no native secret enters its captured PTY stream). The driver refuses credential echo and retains
no raw terminal output. HTTP session bodies, cookies and tokens are not exported.

The only explicit operator prerequisites supplied by the fixture are **isolated
guest DNS** (`/etc/hosts` for the three canonical routes to the guest ingress) and
an explicit HTTPS client context trusting **only the installer's exported public
CA**. No CA private key leaves its custody boundary. These do not replace an
installer package, image, secret, application or boot step. Any required manual
installer workaround is a FAIL/product gap, not an acceptance shortcut.

## Required evidence

The setup result must include the basic-install approvals, native-onboarding
handoff and installed boot-gate markers, and account setup explicitly pending.
No personal Owner/Homarr input, application login or dashboard customization is
required or performed. Only independent actual readbacks can pass the gate;
incomplete qualification/recovery messaging is never silently promoted to PASS.

Before and after exactly one guest reboot, the harness requires:

- actual healthy running LLDAP, Caddy, Authelia, Arcane and Homarr containers,
  exact Compose service/project labels and observed immutable image IDs;
- trusted issuer discovery/JWKS, Homarr live/ready endpoints;
- trusted Arcane public local-auth enabled/OIDC disabled HTTPS handoff (no admin login);
  native initial credential remains private application state and first sign-in pending;
- reachable native Homarr/Arcane handoffs, working private LLDAP operator access,
  and account setup still pending, without personal account/claim/ACL mutations;
- exact installed manifest-verified boot release bytes/modes, unit and mandatory
  Docker dependency; after reboot, an active gate and actual monotonic proof that
  the gate completed before Docker started;
- a changed kernel boot ID, unchanged machine ID, new runtime generation,
  unchanged durable config/custody fingerprint and same image IDs.

The readback does not call onboarding `apply`, restart services, reproject secrets,
repair databases, reset passwords or replay unknown operations. In particular it
avoids Homarr's layout-repairing `getBoardByName` GET. After reboot, only bounded
read-only service-health settling is retried; application authentication is not
silently retried.

Evidence allowlist: public input archive/driver copies and digests, closed event
names/public approval tokens, booleans, image IDs, private deployment fingerprints,
boot/machine IDs and stage/status/timing metadata. Evidence lives in the new
private scratch output, never Git. There is no QEMU serial or CLI transcript.
`progress.json` names the current host stage; `guest-*.json` retains exact sanitized
stage outcomes; `report.json` is the final verdict. `qemu-process.log` contains
QEMU's own process diagnostics only, not a guest console. Review evidence before
sharing it.

Cleanup first stops/reaps the owned QEMU process, then removes only the leased
runtime disk/seed/SSH material and independently bind-tests the released forwarded
port. A cleanup problem forces FAIL; it does not authorize broad deletion.
The checksum-verified public base cache and nonsecret evidence remain. No guest
is intended to survive the invocation.

## Evidence status

The initial baseline-only run reached actual clean Ubuntu and reported over 20 GiB
free space. Docker, SOPS, age and age-keygen were absent; Git was already in the
official image. It stopped/reaped QEMU, removed its owned runtime and released its
SSH forward. This is **not** the full installer or reboot result. Full acceptance
must be reported separately against the exact tested archive digest and source
commit. Backup/escrow/tested restore remain separate recovery criteria; this
harness does not claim them.

### Real archive attempts and correction

The complete `0c2f297c` development archive (SHA-256
`ae32547f8010ee981ef5cf18f40d7bfea2fa4a7b5ce8efd91e64ea312bcacca4`)
was exercised twice in separate fresh guests. Both runs completed the normal
approved prerequisite acquisition and strict post-acquisition gates, then stopped
**before image acquisition approval**. These are FAIL results, not foundation or
reboot qualification. Both stopped/reaped QEMU, removed the owned runtime and
released the loopback SSH port; no manual package/image workaround was applied.

The second run's explicit read-only diagnostic observed Docker returning
`Error response from daemon: No such image: authelia/authelia:...@sha256:...`
for the literal `docker.io/authelia/authelia:...@sha256:...` inspection. The
installer incorrectly classified that equivalent missing-image response as a
daemon inspection failure. Commit `9c6dce75` accepts only exact equivalent default
registry/repository aliases in the missing-image diagnostic; original pinned
source and command tokens remain unchanged. A real-observation regression failed
before the correction and passed afterward; unrelated image/daemon/permission
errors still refuse. No package, image pin, policy or timeout was weakened.

The diagnostic is not a replacement installation step: it permits only
`docker image inspect` after this already-failed CLI boundary and can never turn
the original FAIL into PASS. Only allowlisted public missing-image errors for
the exact source reference or equivalent aliases are exported; other stderr is
withheld. A new immutable `9c6dce75` archive, version `0.0.0-dev.3`, was built for
the next complete attempt. Its SHA-256 is
`179c4e011a246b6c4648773ba2e59cccd373cf577c6b2884311c19731f611297`.

That archive passed the original refusal boundary and reached actual CLI-owned
image pulling, but the attempt failed when QEMU aborted with
`qemu_memalign: failed to allocate 33554432 bytes at alignment 64: Cannot allocate memory`.
The inherited 6 GiB virtual-address-space cap came from the catalog's 2 GiB RAM
profile; this harness uses 3 GiB RAM. The installer-only VA cap was raised to a
still-bounded 8 GiB for the retry, without changing guest RAM/vCPU/disk, image,
archive, product timeouts/policy or the catalog helper. A focused bound regression
failed before the harness correction and passed afterward. QEMU was reaped,
the runtime removed and the forwarded port released after the failed attempt;
it is not counted as service/reboot acceptance.

### Required-KVM harness verification (not release acceptance)

Fake-only tests cover the exclusive KVM/host argv, default TCG preservation,
missing/denied device, wrong API, refused empty-VM creation, descriptor cleanup,
no image/output/QEMU effects on preflight refusal, truthful selected-accelerator
reports and no retry after a failed QEMU launch. On the local host `/dev/kvm` was
absent. The real CLI invocation below exited 1 with
`required KVM unavailable or unusable`, created no output directory, and an
`execve` trace confirmed no QEMU/image/SSH subprocess was launched:

```bash
WILDSTONE_INSTALLER_VM=1 python3 -B -m bootstrap.tests.real_installer_smoke \
  --require-kvm --baseline-only --output "${TMPDIR:?}/installer-kvm-negative-UNIQUE"
```

This is only refusal evidence. No accelerated guest or hosted-runner acceptance
has been executed for this change. A later authorized run must verify usable
KVM and scratch headroom on its actual runner, then exercise the exact fresh
archive through unchanged health/TLS gates and reboot. The prior TCG Homarr
failure remains unresolved; hardware acceleration is a controlled comparison,
not a proven product fix or reason to declare readiness.

### Basic account-free diagnostic attempt

The user-directed basic profile was exercised from immutable source `b589a79a`,
archive `0.0.0-dev.9` SHA-256
`16a6535d4de99e875ac727d26a68105e7c681a91abeab21619333c2a07e3259a`,
initial driver SHA-256
`78687caf7df89b106acf5f79dea519ac848d5d36c425e05f05be00d7323c59b6`.
The actual CLI requested no personal account, password, Owner or Homarr-claim
approval. It reached and failed **Homarr container health**, now exported as the
closed `Homarr incomplete at: container health.` diagnostic.

Pre-cleanup evidence observed a running Homarr with zero restarts and Docker
health process timeout exits (`-1`), with total recorded durations including
13.303, 16.707 and 30.198 seconds despite the configured 5-second health budget.
The exact canonical Node health program also failed under a separate 45-second
outer diagnostic bound (observed elapsed 30.801 seconds; a later run 23.272).
Separate direct in-container 4-second HTTP probes failed; independent trusted
Caddy TLS succeeded, with ready returning 200 once in 7.132 seconds while live
timed out. Later both trusted HTTP reads timed out. Thus an **outer-startup-only**
fix is not proven: inner HTTP/dependency responsiveness is also failing.
Closed log categories subsequently identified Redis/ioredis/ETIMEDOUT and a
command timeout, without exporting raw messages, credentials or session data.
Guest memory pressure was zero with over 2 GiB available; CPU/runqueue contention
was observed. These are measured facts, not a claim that a specific Redis or CPU
root cause has been isolated.

The owned guest was retained for bounded diagnosis. Its 1200-second diagnostic
hold expired during follow-up work, and the harness then stopped/reaped QEMU,
removed runtime/SSH material and verified port release. This hold expiry is a
qualification shortcoming: no successful minimal fix or full root-cause proof
was obtained before retirement. A late interval-only candidate command failed
without readback; its execution/effect is unqualified and is not a fix proof.
The setup's original FAIL is unchanged. No speculative health timeout/cadence
change was committed and no further fresh attempt was launched without a proven
fix. Onboarding, final handoffs, boot installation and reboot remain unreached.

### Historical commissioning evidence (parked; not current acceptance)

The following older attempts used superseded personal Owner/SSO/dashboard gates.
Their failures and cleanup observations remain historical facts, but their
commissioning requirements are parked and must not override the basic-install
contract above. They are neither current blockers by themselves nor a PASS.

### Native Arcane handoff fresh-archive attempt

Implementation `9a1385a8` and documentation/refusal-test follow-up `adba5f40`
build byte-identical `0.0.0-dev.8` development archives (SHA-256
`a67b62d7726bd939e50d644387e7c68473bcb92a836d7773fd1d4011d835516e`).
One new clean guest exercised that exact archive without manual prerequisites,
manual image pulls or an administrator-login bypass. The run took **2000.84 seconds**
and returned **FAIL**, with verified owned cleanup and no reboot.

The CLI completed approved prerequisites, pinned image acquisition, preparation,
identity/routing and first Owner setup. It passed the new Arcane startup gate
(health, exact image/configuration, trusted HTTPS public local-auth/OIDC settings)
and offered/accepted `start-homarr`. It then returned 1 at **Homarr startup**.
Homarr onboarding, dashboard/SSO ACL proof, boot installation, final private-TTY
credential reveal and reboot were not reached. These remain release blockers.

Before cleanup, the existing bounded diagnostic reverified canonical foundation
bytes and Arcane project/image/mount identity, and observed Arcane healthy with
zero restarts and successful recent health exit codes. Its later public HTTPS
probe failed before an HTTP request was recorded; it is not a second successful
route proof. The current failure diagnostics identify only Homarr startup, not
its health-versus-HTTPS substage; no more specific cause is inferred. A bounded
Homarr-specific failure diagnostic is needed before another expensive retry.
No native credential, raw application logs or terminal transcript was exported.
The owned QEMU was stopped/reaped with return code 0; runtime disk/seed/SSH
material was removed and the forwarded loopback port was independently released.
This is progress beyond the former administrator-login gate, **not** full
installation, final handoff, reboot or release qualification.

### Earlier bounded outcome: Arcane gate blocked

With the installer-only 8 GiB VA bound, the unchanged `9c6dce75` archive ran
for **1522.99 seconds** and returned **FAIL**, not qualification. The real CLI
completed default signed prerequisite acquisition/post-readback, all five pinned
image acquisitions/readbacks, approved foundation preparation/identity receipt,
LLDAP/Caddy/Authelia startup/trusted issuer gates, and the private first-Owner
operation. Its last accepted approval was `start-arcane`; the CLI then returned 1
before offering `start-homarr`. There was no package/image/application workaround.

An Arcane process was observed running in the guest, but that does **not** prove
container health or administrator authentication. This attempt's sanitized event
report cannot distinguish the Arcane health/configuration check from its
administrator HTTPS readback. No raw transcript was retained and no missing
substage is invented. The current driver additionally exports only closed,
source-defined CLI failure diagnostics so the next attempt can identify that
substage without exposing terminal output or credentials.

Homarr startup/onboarding, Owner-to-Homarr SSO/dashboard ACL proof, boot installation
and the guest reboot were **not reached**. Full five-service/reboot acceptance and
release readiness remain blocked on resolving this real Arcane gate. The owned
QEMU was stopped/reaped with return code 0; runtime disk/seed/SSH material was
removed and its loopback port independently released. All prior attempts likewise
reported verified cleanup. Never use these partial results as an installer PASS.
