# Release-owned prerequisites

`bootstrap.prerequisites` supplies the bounded production acquisition API for the
first Ubuntu Server 24.04 amd64 profile. It does **not** provision foundation
services or expose a new CLI command. CLI wiring, archive inclusion and a fresh
released-CLI VM trial remain separate release gates.

## Supported profile and trust

The caller runs as a trusted local administrator on Ubuntu 24.04 x86-64 with
Python 3.12+, the ordinary Ubuntu apt/dpkg toolchain, archive signing keyring and
working HTTPS trust. There is no curl-to-shell, general resolver, daemon,
root-attestation scheme, repository replacement or full OS upgrade. The existing
host-package inspection classifies Docker as absent, usable existing, or refused.
Conflicting/partial/residual runtimes are never removed or automatically repaired.
A usable supported existing runtime and tools are preserved, not repinned.

Release-owned acquisition inputs, not operator research:

| Package | Exact new-install version |
|---|---|
| `containerd.io` | `2.2.1-1~ubuntu.24.04~noble` |
| `docker-buildx-plugin` | `0.30.1-1~ubuntu.24.04~noble` |
| `docker-ce` | `5:29.1.3-1~ubuntu.24.04~noble` |
| `docker-ce-cli` | `5:29.1.3-1~ubuntu.24.04~noble` |
| `docker-compose-plugin` | `2.40.3-1~ubuntu.24.04~noble` |

These are the Docker pins in `docker-noble-amd64-qualification.json`; that file's
historical cloud-image dependency closure/source hashes are **not** universal
requirements. The official Docker source is
`https://download.docker.com/linux/ubuntu`, suite `noble`, component `stable`,
architecture `amd64`, with explicit `Signed-By` using the bundled public
`docker-signing-key.asc`. Its SHA-256 is
`1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570`.
The public key was independently fetched from
`https://download.docker.com/linux/ubuntu/gpg` and matched byte-for-byte by digest.

Existing working Git 2.x is preserved and its observed version retained. If Git
is absent, apt selects it from the current signed configured sources during
preparation; its exact version and new dependency closure are displayed in the
plan and explicitly pinned for execution. No operator-supplied Git version,
source hash, historical snapshot or package-closure research is needed. An
installed but unusable Git is a refusal, not permission to replace it.

### Verified standalone tools

Official URLs and artifact SHA-256 values are the same inputs already reviewed
in `.github/workflows/architecture.yml`:

- SOPS 3.13.3:
  `https://github.com/getsops/sops/releases/download/v3.13.3/sops-v3.13.3.linux.amd64`
  — `e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b`.
- age 1.4.0 archive:
  `https://github.com/FiloSottile/age/releases/download/v1.4.0/age-v1.4.0-linux-amd64.tar.gz`
  — `63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd`.

Both are fetched over certificate-validated HTTPS and checked against release
constants before any package installation or executable publication. The age
archive is never extracted to arbitrary filesystem paths: only regular members
`age/age` and `age/age-keygen` are read into memory. The independently observed
member hashes are:

- `age`: `6626cb0c408c915ed7a0142e07a372407b7026acc851ae9850bdfed17f5707af`.
- `age-keygen`: `bcc001aa922dd062ebc8a83385abac101737e3cab7e7efc316097c374fabb7e3`.

Missing executables are published without replacement at `/usr/local/bin/sops`,
`/usr/local/bin/age` and `/usr/local/bin/age-keygen`, mode `0755`, using complete
fsynced temporary files and no-overwrite hard links. Existing unknown/broken or
unsupported tool versions are refused. Symlink/conflicting paths are preserved.
SOPS inspection uses `--disable-version-check --version`, avoiding its upstream
update check and multiline warning. This is hash-pinned artifact acquisition,
not a claim of independently verified release-signature provenance for SOPS/age.

## Approval and operation evidence

1. Call `default_policy()` for the release-owned preflight policy, or supply an
   already valid caller policy for a controlled test.
2. Call `prepare(policy)`. It reuses strict preflight/runtime/package inventory,
   fingerprints **current** apt source files and records tool observations.
   When packages are missing, it obtains signed apt metadata and simulates the
   exact new operation in private scratch state. It does not install packages,
   create persistent apt sources, publish tools, or start services.
3. Show `plan.packages`, `plan.requests`, `plan.missing_tools`, `plan.sources`,
   `plan.inventory`, the documented file destinations and `plan.blocked_changes`
   to the local administrator. Keep detailed host inventories private. The
   `operation_id` binds this evidence and the release tool profile to approval.
4. A decline must not call `execute`. Calling `execute` with a missing/wrong
   approval also refuses before observation, metadata acquisition or writes.
5. Call `execute(plan, policy, approval=plan.operation_id)` only after that human
   approval. It reinspects and rebuilds the plan, verifies all needed tool
   artifacts, reacquires metadata and checks the same exact package diff before
   persistent source/package/tool changes.

`prepare` is an online **preparation** operation, not an offline preview: private
scratch files and network requests are explicit. Production uses a private
`APT_CONFIG`, disabled host apt.conf/main/parts hooks and private source/list/
archive/log directories. The host dpkg status is read for dependency resolution;
planning never writes shared apt lists/cache or invokes package maintainer
scripts. Original Ubuntu sources remain unchanged. For a new Docker install,
only the owned Docker key/source paths in `host_packages.py` are added.

Simulation deliberately permits the solver to *describe* removals/upgrades,
including exact old/new versions, rather than hiding the diff behind apt flags.
Any removal or change to an existing package sets `blocked_changes`.
**Approval cannot override that block.** Execution stops under the no-upgrade
policy; a separately authorized policy revision is required for legitimate OS
dependency changes. No automatic snapshot search or full-upgrade workaround is
performed. The install command explicitly pins the full approved new package
closure and retains `--no-remove --no-upgrade --no-install-recommends`.

Success requires real post-inspection: exact acquired dpkg versions,
Docker/Compose capability and new-install versions, supported executable
versions, and non-refused strict preflight. `ready` means prerequisites only,
never foundation/identity/dashboard/recovery completion. All-installed reruns
inspect the real state without package commands or file writes. Package command
or post-install failures return `uncertain`/`refuse`, never synthesized success.
There is no automatic rollback or repeated install. Partial Docker state is
refused for manual diagnosis; partially published tools can resume through a
fresh inspected plan and fresh approval, preserving already installed files.

## Default preflight policy and resource honesty

`ubuntu-24.04-amd64-policy.json` is a release-owned first profile, not a promoted
fixture. It declares Ubuntu 24.04 x86-64, Docker 29.1.3 / Compose 2.40.3 floors,
canonical Caddy/identity ports and `/srv/wildstone` root ownership, no mandatory
NAS mounts, a DNS probe, and a stable installation-identity contract.

The **10 GiB free-space guard is provisional operational headroom**, not an
experimentally established hardware minimum. CPU and memory are observed by
preflight, not claimed validated minima. Workload sizing, small-memory limits,
and full-disk installation boundaries still need measurement. Tested software
versions do not establish universal hardware suitability. The CLI must create
and preserve the declared installation identity when it creates the durable
installation root; this prerequisite API deliberately does not pre-create that
root or invent identity for an existing installation.

## Evidence and remaining release gates

- Earlier disposable-VM Docker prerequisite evidence is documented in
  `tests/PREREQUISITE-VM.md`. The later operator trial reported actual manually
  acquired Docker 29.1.3, Compose 2.40.3, SOPS 3.13.3 and age 1.4.0, followed by
  healthy foundation/Owner sign-in/dashboard checks. That manual acquisition is
  **not** a fresh CLI execution of this new API.
- This implementation's controlled-runner tests exercised absence → actual
  command-adapter invocation → exact post-readback, all-installed preservation,
  Git-only acquisition, decline, signed-update/hash failures, exact source
  drift, blocked upgrades/removals, partial package refusal and fresh-plan tool
  resume. They never installed packages on the development host.
- Independent real scratch-only apt evidence: signed Ubuntu/Docker metadata
  acquisition exited `0`; an empty dpkg-status **simulation fixture** resolved
  34 new packages including all five exact Docker pins, with no blocked changes.
  A copied populated status exposed three existing-runtime removals and was
  correctly treated as blocked. Empty status is not a real Ubuntu image or
  installation qualification. An invalid Docker key made update exit `100`
  with `NO_PUBKEY 7EA0A9C3F273FCD8`.
- Both official tool artifacts were downloaded, hash-checked and published only
  beneath scratch. Real version commands exited `0` with `sops 3.13.3`,
  `v1.4.0`, `v1.4.0`. No shared-host package install or primary test-VM mutation
  was performed.

Still required: CLI plan/approval wiring and default identity integration,
release payload inclusion of this module/policy/key/pins, independent review,
real fresh-VM acquisition through the assembled CLI (including interruption and
rerun), complete foundation/archive qualification, CI/merge and published release
command verification. Neither unit tests nor scratch metadata simulation replace
that gate.
