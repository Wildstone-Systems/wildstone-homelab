# Clean-VM Docker prerequisite qualification

This is an opt-in **prerequisite-only** smoke, not the foundation installer or a
release artifact. It executes `bootstrap.host_packages` inside a disposable,
checksum-verified Ubuntu 24.04 minimal amd64 guest. It never uses host Docker,
installs host packages, contacts a household host, or changes the CLI preview.

## Inputs and authority

- Image: `https://cloud-images.ubuntu.com/minimal/releases/noble/release-20261203/ubuntu-24.04-minimal-cloudimg-amd64.img`
- Image SHA-256: `104057a8e744fa36b713544e6b8e73dc7af2ecbfd4fc24914b518b708906041d`.
- Signing key: `bootstrap/docker-signing-key.asc`, obtained from
  `https://download.docker.com/linux/ubuntu/gpg`, as linked by
  [Docker's official Ubuntu instructions](https://docs.docker.com/engine/install/ubuntu/).
  Public primary fingerprint: `9DC858229FC7DD38854AE2D88D81803C0EBFCD88`;
  signing subkey fingerprint: `D3306A018370199E527AE7997EA0A9C3F273FCD8`.
  ASCII-armored file SHA-256:
  `1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570`.
- `bootstrap/docker-noble-amd64-qualification.json` holds the explicit source-file
  hashes, five Docker package pins, and nine newly required Ubuntu dependency
  pins. They were selected from the official stable noble amd64 package index
  and a real signed-apt simulation on this exact image. Engine `29.1.3` and
  Compose `2.40.3` match the runtime versions already used by the repository's
  separate reboot fixture; package provenance here is Docker's official apt
  repository, not Ubuntu's Docker distribution. This is a qualification input,
  not an automatic default for arbitrary Ubuntu installations or a security
  maintenance/update policy. Changed images, source files or dependency closures
  require another explicit review; the smoke does not learn and approve pins.

## Running

Prerequisites are Python's standard library, `qemu-system-x86_64`, `qemu-img`,
`ssh`, `scp`, `ssh-keygen` and `ssh-keyscan`, plus network access to the pinned
Ubuntu image and the configured public Ubuntu/Docker apt repositories. No host
Docker daemon, cloud account, host private SSH key or agent is required. Set
`TMPDIR` to an existing private scratch directory with sufficient disk space;
the smoke creates a new private evidence directory beneath it and refuses to
reuse existing output. For example, from the repository root:

```bash
WILDSTONE_PREREQUISITE_VM=1 \
WILDSTONE_QUALIFICATION_OUTPUT="${TMPDIR:?}/prerequisite-$(date +%s)" \
python3 -B -m unittest bootstrap.tests.test_real_host_packages_smoke -v
```

The explicit opt-in authorizes this fixed package operation **only in the new
disposable guest**. It is not the future CLI's operator approval interface.
Ordinary unit discovery skips the VM test with an instruction to opt in; a
skipped VM test is not acceptance evidence.

The smoke reuses the catalog reboot harness's checksum cache, retained image/disk
file descriptors, owned-directory leases, bounded subprocesses, loopback-only
SSH forward, guest host-key pinning tied to the QEMU-owned listening socket,
process-group retirement and identity-checked cleanup. Only a small seed removes
that fixture's package provisioning; cloud-init cannot install Docker before
adapter approval. SSH keys are generated per run and removed with the seed/disk.

This qualification intentionally uses the existing **TCG, one vCPU, 2 GiB** seam,
records KVM availability and elapsed boot/runtime, and budgets 2400 seconds with
reserved cleanup time. Existing per-process QEMU resource limits also apply.
Each real adapter apt command retains its original 300-second timeout. There is
no shared-host or alternate-package fallback if software emulation is slow.

## Evidence and refusal boundaries

Discovery first acquires signed indices into a separate guest-only source/list
cache and simulates the explicit pins. It installs no package and rewrites no
system apt source. Exact new closure and base source hashes must match checked-in
inputs; differences produce `policy-review-required`, not approval or success.
The adapter then independently performs its actual system-source write, signed
`apt-get update`, exact-closure simulation and pinned installation. No apt trust
bypass, removal, upgrade, recommended-package expansion or convenience script is
used.

The guest checks refusal without approval before source/key writes, then calls
`execute` with the approved operation ID and its normal real subprocess runner.
A recording subclass delegates to that same runner solely to retain diagnostics;
it does not simulate commands, alter argv or change its environment/timeouts.
Actual package status/version and strict existing preflight gate `ready`.
The planned foundation storage directory remains absent: this gate does not
fabricate an installation identity or create foundation state merely to satisfy
preflight. An earlier real run installed all pinned packages successfully but
correctly refused the harness's prematurely created, identity-less storage;
a RED→GREEN regression corrected the fixture, not the adapter or preflight rules.

A tiny fixture imports only `/usr/bin/true` and its two runtime libraries from
the verified guest into a local image. Compose starts the container without
pulling another image, reads its actual zero exit status, and removes its own
project. A working runtime rejects both reacquisition and replay of the stale
approved plan. Reboot changes the kernel boot identity, then re-reads strict
preflight and runtime availability without reinstalling Docker. SSH can become
available before a TCG guest finishes booting: post-reboot read-only observation
has a separate 180-second readiness budget, retains every attempted report, and
keeps preflight's unchanged five-second command limits. It never retries apt or
repairs a service. An earlier run correctly reported `reboot-refuse` when all
three early Docker probes timed out; that result is not counted as a reboot pass.

Evidence stays outside Git: `report.json`, `guest-report.json`, captured guest
stderr, discovery apt logs, actual adapter argv/return-code/stdout/stderr JSONL,
runtime lifecycle log, and QEMU console. These contain only disposable guest
observations but should still be reviewed/redacted before sharing. The input tar
contains only the selected public bootstrap code and qualification policy, not
SSH private keys. Disk, cloud seed, known-host record and disposable SSH material
are removed by identity-checked cleanup after QEMU is stopped/reaped. The verified
base-image cache and evidence remain for inspection. No fixture VM is intended
to remain running after return.

## Recorded prerequisite outcome

The real opt-in gate **passed** on 2026-12-18 UTC against the approved production
adapter/preflight/CLI bytes from
`3581cfb1c58edf175e2eef60a1c8c40e8fb38cef`; those production files were not changed.
The copied seven-file guest input archive was checked byte-for-byte against the
worktree. Only qualification code/data and this documentation are added.

- Actual adapter signed index update, exact-closure simulation and installation:
  **all three returned 0**, including acquisition of Docker's noble `InRelease`.
- **14 newly installed exact pins**, no upgrades or removals; fresh dpkg status and
  Engine **29.1.3** / Compose **2.40.3** version readbacks matched policy.
- Strict preflight: **pass** after installation and **pass** after reboot.
- Real local-image Compose container: observed exit **0**, followed by project
  removal; no external container image was pulled.
- Approval refusal, existing-runtime reacquisition refusal and stale-operation
  replay refusal: **verified**.
- KVM was absent. Software emulation reached initial SSH in **174.64 seconds**;
  the complete successful gate, reboot and cleanup took **781.07 seconds** within
  the 2400-second budget. The retained post-reboot reports show one early refusal
  followed by a strict pass within the bounded read-only readiness window.
- All **five** disposable qualification attempts were stopped/reaped. Their owned
  runtime directories were absent and every forwarded port was independently
  bind-tested after cleanup. No host/household package or shared Docker mutation
  occurred.

Verification commands and outcomes:

```bash
# Real guest, with the opt-in/output variables shown above: 8 tests, OK, no skips.
python3 -B -m unittest bootstrap.tests.test_real_host_packages_smoke -v
# Ordinary offline regression: 207 tests, OK, 1 explicit VM opt-in skip.
python3 -B -m unittest discover -s bootstrap/tests -p 'test_*.py' -q
# 56 tests, OK; boundary checker: 0 violations.
python3 -B -m unittest discover -s tools/architecture -p 'test_*.py' -q
python3 -B tools/architecture/check_boundaries.py
git diff --check
```

The successful evidence directory additionally contains
`qualification-verification.json`, `source-verification.json` and
`cleanup-verification.json`. These aggregate/assert the exact readbacks and
cleanup rather than replacing the underlying real command logs.

## Still outside this gate

No LLDAP, Authelia, Caddy, Homarr or Arcane foundation is installed by this smoke.
CLI approval/application wiring, complete configuration and secret generation,
boot-time secret projection, real identity/SSO and supported Homarr owner
onboarding, dashboard ACLs/links, independent local Arcane credentials, routing
and DNS/certificate prerequisites, data-preserving resume/interruption, recovery,
and a checksummed release archive exercised agent-free on a clean VM remain
release work. Package/prerequisite qualification does not satisfy those criteria.
