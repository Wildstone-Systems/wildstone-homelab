# Fixed foundation adapter and disposable qualification

This is a bounded source-tree adapter, **not the released installer**. The public
`bootstrap.install` preview is unchanged. No five-service readiness, release,
Homarr/Arcane onboarding, household DNS/client trust, independent recovery, or
reboot qualification is claimed.

## Preparation/startup boundary

`bootstrap.foundation.Settings` requires an explicit RFC1918 ingress IPv4,
non-overlapping RFC1918 routing subnet, and numeric Caddy/Arcane UID/GID. Only the
existing fixed `wildstone.home.arpa` hostname profile and canonical pinned Compose
projects are supported. Production uses root `/`; alternate roots are isolated
filesystem-test fixtures, not an alternate deployment contract.

- `plan(settings)` is read-only. It discloses file/state destinations, image pins,
  the temporary Authelia digest helper, all fourteen secret paths, ownership,
  custody, startup order, and remaining gates. Its approval token binds the exact
  inputs, configuration bytes and adapter source. The caller must present this
  reviewed token explicitly to `prepare`, `start`, or `first_owner`.
- `prepare` refuses missing approval before effects, and refuses unknown existing
  configuration, identity/runtime, or durable state rather than adopting it.
  Reviewed tools must already exist; this adapter never installs/downloads tools.
  Production preparation requires root.
- Preparation copies the **four canonical Compose files byte-for-byte**, creates
  path-only `.env` files, reuses the canonical Authelia configuration, and renders
  only the three foundation Caddy routes and exact DNS records. LLDAP has no proxy
  route and remains loopback/SSH-only. The DNS fragment is an operator input; it
  does not change a household resolver.
- One custody-schema document contains twelve identity artifacts and two Arcane
  artifacts. The exact Homarr client plaintext feeds the pinned Authelia private
  PTY digest helper; only its digest enters Authelia. RSA private-key generation
  stays in memory. There is no plaintext secret argument/environment or Git file.
  Existing custody APIs initialize, seal `foundation.sops.json`, verify and
  project the complete document once.
- Configuration stays root-owned. Canonical project directories/files are
  `0750`/`0640`, with the explicitly selected Arcane group allowed to read the
  path-only project definitions. This is not a containment boundary for Arcane's
  rootful Docker authority. Runtime secrets remain root-owned `0600` in `0700`
  custody directories; Caddy/Arcane durable data has the reviewed UID/GID.
- `start` verifies existing bytes/permissions/projection, creates or verifies the
  explicitly owned routing network, refuses existing Compose config-hash
  conflicts, then executes real Compose startup and health readback for **LLDAP,
  Caddy, Authelia**, in that order. It never starts Arcane/Homarr. Failures report
  the incomplete stage without down/reset/credential rotation.
- Caddy exports only its single public root certificate, atomically and without
  replacing a conflicting file. Discovery/JWKS use that CA, verified TLS
  hostname/SNI, the explicit private ingress connection and same-origin JWKS.
  There is no `-k`, insecure TLS fallback, redirect following, or proxy use. This
  explicit-IP probe does not prove household DNS or client trust is configured.
- `first_owner` delegates to the existing first-Owner CLI, including its hidden
  `/dev/tty` password input, credential proof before grants, lock and crash-safe
  inventory transitions. No new account/password implementation is introduced.
- Same-boot preparation reruns verify exact existing state without generating,
  resealing or reprojecting secrets. Configuration/permission conflicts remain
  untouched. A missing generation (including after reboot) refuses; no boot-time
  reprojection unit is installed. An interrupted preparation before a complete
  generation requires deliberate recovery, not automatic key regeneration.

## Tests and reviewed tools

Ordinary tests use isolated directories and a deliberately simulated custody
runner. They are **not** real SOPS/container acceptance. Tests also exercise real
OpenSSL key generation, a real local TLS fixture with trusted/untrusted CA cases,
a real hidden terminal with a simulated digest tool, and CLI-only Compose
rendering/hash of all four assembled projects without a Docker daemon lifecycle.

```bash
python3 -B -m unittest bootstrap.tests.test_foundation -v
python3 -B -m unittest discover -s bootstrap/tests -p 'test_*.py' -q
python3 -B tools/architecture/check_boundaries.py
python3 -B tools/architecture/check_compose.py
```

The optional VM driver reuses the existing checksum-image, QEMU, pinned SSH,
resource-budget and identity-checked cleanup machinery. It provisions a fresh
Ubuntu 24.04 minimal amd64 guest with the already reviewed prerequisite adapter,
not host packages/Docker. It has a 3600-second aggregate TCG budget, with existing
per-command bounds and reserved cleanup time. Forwarded SSH is loopback-only;
keys, cloud seed and disk are disposable.

For tools it accepts only the **already reviewed architecture CI pins**:
SOPS `3.13.3` binary and age `1.4.0` archive, with the exact URLs/checksums in
`.github/workflows/architecture.yml`. Supply these public files as `sops` and
`age.tar.gz` in a private scratch directory. The driver checks their hashes before
VM creation, bundles only selected public runtime inputs, and copies tools only
inside the owned guest. This does not establish a general clean-host tool/package
acquisition policy.

```bash
WILDSTONE_FOUNDATION_VM=1 \
WILDSTONE_FOUNDATION_OUTPUT="${TMPDIR:?}/new-foundation-qualification" \
WILDSTONE_FOUNDATION_TOOLS="${TMPDIR:?}/foundation-reviewed-tools" \
python3 -B -m unittest \
  bootstrap.tests.test_foundation.FoundationTests.test_real_disposable_guest -v
```

The guest smoke is explicitly guarded by the isolated-guest flag, root and QEMU
identity. It is a test helper, not permission to execute it on a shared VM. It is
intended to exercise actual complete preparation, interrupted LLDAP startup,
routing/Authelia and trusted issuer/JWKS, existing private first-Owner CLI and
password/group readback, same-boot rerun and conflict preservation. Until all of
that executes successfully, the test is not acceptance evidence.

## Recorded source verification

Sequential RED→GREEN was executed before each implementation increment. Observed
REDs included missing foundation module, complete secret generation, approved
preparation, same-boot verification, runtime/tools, signing-key and private digest
helper, startup, network, Compose health readback, existing-container guard,
public-root export, trusted discovery/JWKS and first-Owner seam. Later REDs caught
premature writes around foreign durable state, unchecked custody/state/project
directory modes, missing production-root enforcement and incomplete plan effect
disclosure. Each was followed by an executed GREEN, not a planned test run.

Final source checks:

| Check | Actual result |
| --- | --- |
| Foundation suite | 25 tests, OK, 1 explicit real-VM opt-in skip |
| Bootstrap regressions | 232 tests, OK, 2 explicit VM opt-in skips |
| Identity / Caddy tests | 188 / 46 tests, OK |
| Homarr / Arcane tests | 40 / 244 tests, OK |
| Recovery tests | 62 tests, OK |
| Architecture tests | 56 tests, OK |
| Boundary / Compose checks | 0 violations / 0 violations, 7 projects |
| `git diff --check` | clean |

## Actual disposable-guest outcome: blocked before foundation preparation

One real attempt reached SSH under TCG in **175.98 seconds**, then the unchanged
reviewed package adapter reported prerequisite **ready**. The checksum-verified
CI SOPS/age tools were supplied successfully. The guest then refused with:

```text
reviewed dependency unavailable: git
```

The selected minimal image does not provide Git, and the approved Docker package
policy does not include a Git dependency closure. No unreviewed apt install,
source change, mutable download, fixture tool substitution, or host fallback was
performed. **A narrow reviewed Git acquisition/closure decision is required**
before retrying real foundation qualification.

The attempt took **587.8 seconds** and returned `status: blocked`,
`stage: reviewed tools`, `reboot_qualified: false`. No production foundation
preparation, SOPS sealing/projection, service startup, first-Owner provisioning,
or real issuer/JWKS request was reached. Source-only unit results must not be
reported as those real service results. The archived source hashes identify the
exact attempted inputs; this is not an exact-head runtime PASS.

Private scratch evidence remains in `${TMPDIR}/foundation-qualification-01/`:
`report.json`, `guest-report.json`, `guest.stderr`, `source-hashes.json`, the public
input archive, and QEMU console. The owned QEMU process exited `0`; the runtime
directory containing SSH keys/seed/disk was removed. Independent follow-up checks
confirmed the PID absent, runtime directory absent, and SSH port bindable. Only
public cached image/tools and evidence remain. No shared-host or household
package/container mutation was used.

## Git closure follow-up: policy review required; capacity pause

A later disposable-guest **discovery-only** attempt reused the same fixed Ubuntu
image, Docker key and Docker package pins. It acquired signed Ubuntu/Docker
indices in the existing isolated guest cache and simulated the existing exact
pins plus `git`; it did not execute adapter acquisition or install any package.
This was research input, not a newly approved mutable Git install path.

The real simulation selected Git/Git-man `1:2.43.0-1ubuntu7.5`, with nine additional
new packages beyond the fourteen reviewed Docker prerequisites:

| Additional package | Observed version, not an approved pin |
| --- | --- |
| `git` | `1:2.43.0-1ubuntu7.5` |
| `git-man` | `1:2.43.0-1ubuntu7.5` |
| `libcurl3t64-gnutls` | `8.5.0-2ubuntu10.16` |
| `liberror-perl` | `0.17029-2` |
| `libgdbm-compat4t64` | `1.23-5.1build1` |
| `libgdbm6t64` | `1.23-5.1build1` |
| `libperl5.38t64` | `5.38.2-3.2ubuntu0.8` |
| `perl` | `5.38.2-3.2ubuntu0.8` |
| `perl-modules-5.38` | `5.38.2-3.2ubuntu0.8` |

Crucially, apt also proposed **one existing-package upgrade**:

```text
perl-base: 5.38.2-3.2ubuntu0.7 -> 5.38.2-3.2ubuntu0.8
1 upgraded, 23 newly installed, 0 to remove and 32 not upgraded.
```

`--no-upgrade` does not prevent every dependency-driven upgrade in this
simulation. Existing safety checks correctly prevent treating this as an
additional-new-packages-only closure: the discovery parser rejects the upgrade's
`Inst ... [old-version] ...` syntax, and explicitly pinning the replacement would
hit the production adapter's `existing package would change` refusal. The wrapper
therefore recorded `status: blocked` with a JSON-decoding error after the guest
raised `closure discovery requires review`; the retained raw apt simulation,
not that wrapper error, identifies the concrete dependency-policy blocker.

No expanded policy was committed. A test-first candidate for separate foundation
policy selection reached its expected RED before implementation; that candidate
was discarded when real discovery exposed this upgrade. The narrow next decision
is whether an exact, signed, **no-existing-package-change** Git/Perl closure can
be obtained for the fixed image and reviewed sources. If not, a separately
reviewed image/source-snapshot refresh is needed; neither an upgrade exception,
unsigned download nor a new resolver framework is justified. Older package
availability and an alternative closure have **not** been qualified.

The sole already-running guest was allowed to finish its bounded discovery after
a capacity-pause instruction arrived. No second guest or full foundation retry
was started. SSH took **174.31 seconds**; discovery and cleanup took **304.71
seconds**. The owned QEMU exited `0`; independent checks found its PID absent,
its runtime directory absent, and its loopback SSH port bindable. Existing guest
resources were not increased. No intended primary VM, Proxmox or shared host was
changed.

Private evidence is retained in `${TMPDIR}/foundation-git-discovery-01/`:
`report.json`, `guest.stderr`, `discovery-update.log`, `discovery-simulate.log`,
`source-hashes.json`, `git-discovery-summary.json`, `cleanup-verification.json`,
public input archive and console log. Package adapter/preflight archive hashes
match the unchanged worktree bytes. The summary records 23 proposed new packages,
one upgrade and **no adapter installation executed**. The complete foundation
smoke remains paused pending capacity confirmation and resolution of the Git
closure; no next production foundation runtime stage was reached.
