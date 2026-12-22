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
  the temporary Authelia digest helper, all thirteen secret paths, ownership,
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
- One custody-schema document contains twelve identity artifacts and the stable Arcane
  encryption key. The native initial password stays private in Arcane application
  state and is not a boot projection artifact. The exact Homarr client plaintext feeds the pinned Authelia private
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

### Opt-in browser cookie boundary fixture

The cookie-scope unit tests are source/policy checks only and never launch a
browser. The integration proof requires the reviewed `playwright==1.66.1`
Python package, its matching Playwright Chromium installation, and `certutil`
from `libnss3-tools`. Prepare an owned CA plus a leaf certificate/key whose SANs
cover `wildstone.home.arpa` and `arcane.wildstone.home.arpa`. Then explicitly
authorize only the two loopback TLS listeners, pinned headless browser, private
NSS database and browser-local host mapping with this exact command:

```bash
python3 -B -m bootstrap.tests.real_hostname_cookie_scope \
  --authorize-owned-browser-fixture \
  --ca fixture-ca.crt --cert fixture.crt --key fixture.key \
  --evidence "${TMPDIR:?}/cookie-scope-NEW-UNUSED-NAME"
```

The evidence path must not already exist. The fixture does not alter system DNS,
hosts files or browser profiles; it leaves certificate and hostname validation
enabled and exports only fixed cookie names, attributes and pass/fail facts.
Installing prerequisites or generating certificates is outside this command's
authorization.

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

## Read-only Git pin investigation: source alignment decision

A lightweight follow-up on 2026-12-18 UTC verified Ubuntu archive signatures
with `gpgv` and the installed Ubuntu archive keyring, then verified each downloaded
`main/binary-amd64/Packages.xz` SHA-256 against its signed `InRelease`.
No apt trust override, VM launch, system apt update, install or source write was
used. These were fresh metadata observations, not a repeat of guest acceptance.

| Current accepted pocket | Available Perl version | Verified compressed index SHA-256 |
| --- | --- | --- |
| noble | `5.38.2-3.2build2` | `2a6a199e1031a5c279cb346646d594993f35b1c03dd4a82aaa0323980dd92451` |
| noble-updates | `5.38.2-3.2ubuntu0.8` | `689044ed75704d7fdbaa25716a82e55f7b692fda66f743750bcb8e127f0bad42` |
| noble-security | `5.38.2-3.2ubuntu0.9` | `011f63fee244915483d764fbd01f7e467951a000b8a16932fc6e434137e5fd52` |
| noble-backports | none | `b962c8d83acab25c27b3367cf94b8566d0da28bdf696eb324c263836d9e41a94` |

Every available `perl` package requires **exactly matching `perl-base`**.
The image's installed `5.38.2-3.2ubuntu0.7` therefore cannot be preserved by merely
pinning packages from these current indices. Git itself remains
`1:2.43.0-1ubuntu7.5`; changing its pin does not remove its `perl` dependency.
The moving minimal image's published manifest also still reported Perl-base
`.7`; blindly switching to the moving image is not a demonstrated fix.

Four isolated `apt-get --simulate --no-remove --no-upgrade
--no-install-recommends install ...` probes used only private scratch config,
lists, cache and a **focused fixture containing installed perl-base `.7`**, not
the agent's package status or a full guest inventory:

- Pinning `perl`, `libperl5.38t64` and `perl-modules-5.38` to `.7` returned `100`:
  all three versions were absent from current indices.
- Pinning `perl` to each available release/updates/security version while explicitly
  retaining `perl-base=.7` returned `100` in all three cases, showing the exact
  `perl-base (= selected-version)` mismatch. These failures are not installation
  attempts or full-image closure qualification.

### Concrete proposed source alignment (not yet approved)

Ubuntu's official snapshot at
`https://snapshot.ubuntu.com/ubuntu/20261203T000000Z`, pocket `noble-updates`,
contains the matching `.7` packages. Its `InRelease` signature verified; its date
was `Wed, 02 Dec 2026 19:30:48 UTC`. Its main amd64 compressed index hash is
`461f6f837e98aeea35967a62bc5128f0cb02e642d197bf2e3e79cd7e55f88c9b`.
The actual three public package downloads were verified against that signed index:

| Package, all version `5.38.2-3.2ubuntu0.7` | Verified package SHA-256 |
| --- | --- |
| `perl` | `5e95eaa0db06b3eb4c669c033a6a9347f47c2923c8fd1297c7d9c553c4f8d153` |
| `libperl5.38t64` | `134f2d9341d97b8a3582df4d646f8da19d505aa75eb42e67cefb7570c42be7cc` |
| `perl-modules-5.38` | `8d2652aa897458aa2482be38d1d0fb26745e87450ab5b620b33180ab0078190c` |

Adding **only this candidate snapshot source to the private scratch fixture** and
pinning those three `.7` packages plus Git/Git-man `1:2.43.0-1ubuntu7.5` produced
simulation exit `0`, with no existing-package changes or `Inst perl-base` row.
Its 49 new packages reflect the deliberately sparse fixture, **not** a reviewed
clean-image closure. This establishes an available matching-version route, not
approval, complete dependency qualification or runtime success.

**Recommended next decision:** approve this fixed official snapshot as a
release-qualification source for the three matching Perl packages; retain the
current image, current sources and Docker pins otherwise. Then, after capacity
approval, use the existing guest discovery seam to review the exact full closure
and source-file hashes before the normal adapter runs. Source installation needs
an explicitly approved bounded change: the present adapter writes only its Docker
source and must not silently add the snapshot. Keep signature verification and
all existing-package-change refusals intact. No generic resolver is needed.
This historical source is qualification input, not a security-maintenance policy;
release review must explicitly accept its historical Perl version or instead
approve baseline maintenance.

Alternative: separately approve updating the qualification image's `perl-base`
from `.7` to the reviewed current security version (`.9` at this observation),
then checksum-pin that prepared image and requalify the complete Docker/Git
closure. Do not turn this into an implicit installer upgrade exception. Neither
source alignment nor baseline maintenance was applied by this investigation.

Evidence remains in `${TMPDIR}/git-pin-metadata-01/`: signed releases, signature
logs, compressed/uncompressed indices, isolated apt configuration, `versions.log`,
`simulations.json`, the four failing simulation logs, candidate snapshot simulation
log/JSON and the three verified public packages. Production foundation, package
adapter and qualification policy bytes are unchanged. The capacity pause and
full-foundation runtime/reboot/release gaps remain unchanged.

Documentation-only verification: `python3 -B -m unittest
bootstrap.tests.test_host_packages -v` passed **19 tests**; the architecture
boundary checker reported **0 violations**; `git diff --check` passed. A local
assertion pass matched every newly documented index/package hash and simulation
outcome against retained evidence. No implementation/helper was added, so no new
RED/GREEN implementation cycle or full runtime qualification is claimed.

## Approved qualification-only snapshot alignment

The release-engineering decision above is now **approved for disposable
qualification only**. It is not an Ubuntu-wide installer source default, an
operator research task, or a security-maintenance policy. The production package
adapter, foundation and CLI are unchanged by this qualification change; its
no-existing-package-change rule still applies without an exception.

`bootstrap/git-noble-amd64-snapshot-qualification.json` records the exact signer,
signed metadata hashes, nine candidate additional package/version pins and their
signed-index package hashes. The existing fourteen Docker pins and original base
source hashes are retained. Git/Git-man remain `1:2.43.0-1ubuntu7.5`; only the three
new Perl packages use `5.38.2-3.2ubuntu0.7`. **`perl-base` is not an install pin.**
The candidate closure remains `closure_qualified: false` pending the real guest.

The explicit `--git-snapshot-discovery` guest mode first preserves the actual
`/var/lib/dpkg/status`, verifies the original source inventory, downloads the
exact snapshot `InRelease`, checks its SHA-256, and verifies `gpgv`'s successful
`VALIDSIG` against the Ubuntu archive keyring already present in the image.
It then exclusively creates two qualification inputs, never rewrites a base
source, and retains the original adapter guards:

- `/etc/apt/sources.list.d/wildstone-qualification-perl.sources`, SHA-256
  `ebcb3067b86dd368f2fedcb04c4cd0a5d126816feba746484cbb89e234b856dc`;
- `/etc/apt/preferences.d/wildstone-qualification-perl`, SHA-256
  `f27bf62ec6cb6483d4fc2eaa06969bf57db1ff7cfff20083f482aa9b5c7853b8`.

The source's `Signed-By` specifies
`/usr/share/keyrings/ubuntu-archive-keyring.gpg` and signer fingerprint
`F6ECB3762474EDA9D21B7022871920D1991BC93C`. The preferences allow only the three
new Perl packages from `snapshot.ubuntu.com` at priority 990 and deny all other
snapshot packages at priority -1. Exact `.7` version requests remain mandatory;
there is no trusted/unsigned override, expiry bypass, key downloaded alongside
untrusted metadata, or priority permitting downgrades. The snapshot release hash
is `4aa2de1b3e7d0a78aa11c325374bc6b8c9451ec195c13be2dfa2704f7cddc680`;
its compressed-index hash is recorded above and in policy. Apt independently
checks signed indices and package hashes during its ordinary acquisition path.

### Actual lightweight evidence (no VM launched)

Evidence is retained privately under `${TMPDIR}/git-snapshot-alignment-01/`:

- Fresh snapshot metadata downloaded, exact release/index hashes checked, index
  hash/size matched against signed release, expected signer verified by `gpgv`.
- All **nine** candidate package downloads matched the recorded signed hashes:
  six from the verified snapshot index and three from verified noble release
  metadata. Git/curl snapshot downloads were provenance checks only; the actual
  preferences do **not** allow installing them from the snapshot.
- An actual isolated `apt-get update` using the exact fingerprint-qualified
  source returned **0**. All apt config, state, lists, preferences, caches and
  logs were scratch-only; no shared sources, status, apt hooks or host install.
- Sparse installed-`perl-base=.7` simulations: without snapshot **100**; with
  snapshot **0**, **49** new packages, no existing changes/removals. The same
  snapshot simulation after real signed apt update again returned **0**. This
  proves matching-version availability, **not full-guest qualification**.
- The retained successful prerequisite report also contains all **298**
  post-Docker dpkg-query name/status/version rows. A second isolated replay used
  every row and all 23 candidate pins. Apt returned **0**, but proposed nine new
  packages plus **two bracketed existing-package reinstalls** (`curl` and
  `libcurl4t64`, same version). The unchanged strict parser correctly rejects
  those rows. This replay reconstructs status from recorded inventory only,
  assumes amd64 fixture architecture, and lacks the original Depends/Provides/
  Essential fields. It is not a full dpkg-status replica and cannot establish
  either real-guest failure or success. The original complete status file was
  not retained; do not synthesize those missing fields and call it qualified.

`evidence.json`, `package-and-post-update-evidence.json`, signed apt update log,
`recorded-inventory-evidence.json` and raw simulations preserve these distinctions.
The replay's source report SHA-256 is
`2b093760d6183679b7fdbe4da97b47cba579116f9aaa41486ebfdf618fd47d25`.

### Reproducible next gate — capacity approval required first

**Do not run this while the VM/capacity pause remains in force.** After a fresh
capacity approval, run this from the checkout to reuse the existing checksum-pinned
image, owned QEMU/SSH and identity-checked cleanup. It creates a new disposable
VM; it does not target the primary VM or a shared Docker host:

```bash
python3 -B -c 'import json, os; from pathlib import Path; from bootstrap.tests.real_host_packages_smoke import execute; print(json.dumps(execute(Path(os.environ["TMPDIR"]) / "git-snapshot-full-guest-01", git_snapshot_discovery=True), indent=2))'
```

Expect `policy-review-required`, not installation success. This mode **always
stops before adapter execution**, even if a future metadata flag is changed or
its simulation happens to match candidate pins. The driver exports
`initial-dpkg-status`, `snapshot.InRelease`, signature log, source contents and
hashes, and raw signed-update/simulation logs before cleaning the guest.
Review all `Inst` rows against the actual full guest inventory: no bracketed
existing-package change, removal, omitted dependency or unreviewed source is
acceptable. Review and commit the exact clean-image new-package closure before
separately authorizing an acquisition-mode qualification through the unchanged
adapter. Verify exact dpkg/runtime/preflight readbacks, refusals and reboot there.
A historical `.7` package source remains a release-owner decision, not a
production security-update recommendation. Full foundation and archive/operator
qualification remain pending.

Offline verification for this change: **32 tests, OK, one explicit VM skip** via
`python3 -B -m unittest bootstrap.tests.test_git_snapshot_qualification
bootstrap.tests.test_host_packages bootstrap.tests.test_real_host_packages_smoke
-q`; boundary check **0 violations**; `git diff --check` clean. Missing snapshot
helpers and discovery gating were observed RED before implementation, including
an explicit RED proving a discovery flag must never become install approval.
