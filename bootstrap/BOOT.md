# Fixed foundation boot secret gate

`foundation_boot.py` and the fixed unit template now have a bounded installation
adapter, `boot_install.py`. Normal `--setup` includes it in the disclosed foundation
deployment approval; boot installation is required for basic completion.
Personal account setup and Homarr native onboarding remain pending, not boot gates.
See [OPERATOR.md](OPERATOR.md) for the current basic walkthrough. Source tests and
offline installation do not qualify boot/reboot. Any foundation alpha must carry
its own exact-tag/source/archive verification record from candidate and fresh
published KVM acceptance, including reboot and cleanup, before advertising that
version for operator testing. No tag-specific acceptance is claimed by this text.
Actual installed behavior, Docker restart-policy autostart and all five services
after reboot must be observed in the explicitly authorized disposable VM.

## Fixed custody contract

`foundation_boot.py` reads only the existing foundation profile:

- repository: `/srv/wildstone/config`;
- ciphertext: `secrets/foundation.sops.json` (the only secret document);
- existing identity: `/var/lib/wildstone/custody/age.key`;
- ephemeral projection: `/run/wildstone/secrets/current` ->
  `generations/<24 lowercase hex characters>`.

The helper reuses `secret_custody.Layout`, `verify_repository`, the custody
schema parser, and `project_document`. Every decryption must contain exactly the
`foundation.SECRET_PATHS` artifacts: identity configuration and the stable Arcane
encryption key, not an Arcane bootstrap password. It never generates an identity,
secret, signing key or digest; never reseals ciphertext; never initializes Git;
and creates no new durable receipt or
journal. `verify_repository` validates the existing local `.git` directory,
exact host-recipient SOPS policy, encrypted recipients and decryptable schema;
it does **not** attest Git commit history or validate project configuration.
The boot gate is not a replacement for installation/configuration verification.

Private custody directories must already be owned by the executing user and
mode `0700`; key and ciphertext must be single-link regular files owned by that
user and mode `0600`. The unit runs as root. A new generation uses root-owned
`0700` directories and `0600` files and is published by custody's atomic symlink
replacement. A matching existing current generation is verified byte-for-byte
without changing its target, file bytes or mtimes. Missing files, unexpected
artifacts, malformed documents, invalid policy, unsafe paths, permission
conflicts, missing identity and failed crypto/publication refuse startup; existing
conflicting state is preserved rather than repaired. Failed unpublished
projections use the existing custody cleanup semantics. No plaintext goes to Git,
process arguments, environment values or diagnostic output. Reports list artifact
paths/status only. `SOPS_AGE_KEY_FILE` carries the identity **path**, not its value.

## Unit semantics and installation boundary

The fixed template is
`systemd/wildstone-foundation-secrets.service.in`. Its only substitution,
`@RELEASE_ROOT@`, must be a reviewed, root-owned, non-user-writable absolute
release directory containing the runtime closure, including `bootstrap/` and
`platform/caddy/routes.py` (used by the foundation module). Use a simple path
without whitespace, percent signs, shell syntax or systemd expansion characters;
there is no general renderer or arbitrary project scheduling interface here.
The unit runs `/usr/bin/python3 -I -B <release>/bootstrap/foundation_boot.py`,
resolving imports from that trusted release rather than cwd or `PYTHONPATH`.
SOPS and age-keygen must already be available in the existing custody runner's
trusted fixed PATH. Tool acquisition/pinning remains the installer's job.

`RequiredBy=docker.service` is **install metadata**. Only an explicit approved
`systemctl enable wildstone-foundation-secrets.service` after rendering/installing
creates `docker.service.requires/wildstone-foundation-secrets.service`.
`Before=docker.service` plus that mandatory dependency means failure of the
oneshot prevents Docker's start job from running. `Before` alone would not gate
Docker, and a `Wants` dependency would not fail closed. There is no path condition
that skips missing custody while treating the gate as successful. Docker socket
activation still starts `docker.service` through the same dependency. Merely
copying the template, or starting the gate once without enabling it, is not a
boot guarantee. Enabling does not stop an already-running daemon or its containers.

`RequiresMountsFor` names the actual configuration repository, identity parent,
release root and runtime path; systemd adds Requires/After dependencies for the
mounts needed to reach those paths, including a separately mounted configuration
repository. Mount units/fstab must correctly declare required storage. This does
not discover missing mount declarations, validate optional application-media
mounts, or prevent fallback to a stale underlying directory if an operator omitted
its mount contract. Storage prerequisites remain an installation gate.

The unit is a root oneshot with `RemainAfterExit=yes`, no daemon, no network
lookup, no Compose or Docker calls, no restart loop, no app health/onboarding work,
and no automatic enable/restart behavior. Normal Docker restarts reuse that boot's
projection. It does not monitor manual deletion of `/run` or protect a Docker
process launched outside the systemd service. Do not clear/reproject runtime files
under live containers: bind-mounted files may retain old inodes. Recovery from
manual runtime loss requires explicitly fencing Docker/containers first and
resetting the oneshot's active state before retry. Host root, Arcane's rootful
socket and the installed toolchain remain trusted; this is not malicious-root
containment or a generic boot manager.

## Approved installation adapter

The callable boundary is `boot_install.plan(extracted_bundle, root=Path('/'))`,
then `boot_install.install(extracted_bundle, approval=operator_confirmed_digest,
root=Path('/'))`. Planning only reads public files. The digest binds the manifest
and exact target root; changed bundle content requires fresh approval. Normal
`--setup` captures this exact plan before the friendly deployment approval and
rechecks it before installation; there is no later hash/word transcription.
The parked technical commissioning seam retains a separate `install-boot` prompt.

The adapter requires the actual extracted `MANIFEST.json` and exact `SHA256SUMS`
inventory, checks every manifest file's size/hash, rejects duplicates, unexpected
members, missing runtime modules, links and oversized inputs, then copies only
that fixed public closure plus both checksum metadata files. It never walks a
checkout to infer payload, copies `.git`, tests or private deployment state, or
points systemd at the operator's mutable source directory. Verify the archive's
external checksum/provenance before invoking it; internal checksums are integrity
checks, not a signature or independent release qualification.

The fixed target is `/opt/wildstone/releases/<version>-<manifest-sha256>`.
New files are root:root `0644`, directories root:root `0755`, even under a
restrictive umask. Every existing destination ancestor must be root-owned and
not group/world writable. Exact copies are reused without rewriting bytes or
mtimes. Any unexpected/missing member, unsafe ownership/mode, symlink, existing
unit/drop-in or dependency collision refuses without repairing it. A different
release never replaces an existing unit: deliberate upgrade review is separate.
Partial own writes are retained for inspection; incomplete deterministic release
collisions do not automatically resume or get deleted. Generated/unlisted files
(including Python bytecode caches) count as collisions. The fixed unit uses `-B`
before startup imports so root execution does not create release-local caches;
extracted import and repeat-install tests exercise those exact flags. Arbitrary
unexpected files remain conflicts, not an expanded allowlist.

Only `@RELEASE_ROOT@` is replaced in the existing template. The adapter creates
or verifies `/etc/systemd/system/wildstone-foundation-secrets.service`, runs
`systemd-analyze --root=... --man=no verify docker.service
wildstone-foundation-secrets.service` **before enable**, then runs only
`systemctl --root=... --no-reload enable wildstone-foundation-secrets.service`.
These remain offline commands even when the target root is `/`. There is no
`--now`, live manager reload, secret reprojection, Docker start/restart or reboot.
Exact unit/copy/mandatory dependency readback and another offline graph check gate
`boot-gate-installed-enabled-not-cold-boot-qualified`. Any interrupted/failed step
is incomplete; files or an already-enabled dependency may remain. Do not infer
that the gate is absent just because the CLI could not verify it this run.

Alternate roots are exclusively isolated offline test/qualification filesystems,
not a runtime installer option. Tests substitute the expected owner IDs with the
unprivileged fixture owner; they verify real file modes and real offline systemd
commands, not actual root installation on a running host.

The development/explicit alpha builder and adapter require synchronized exact payload allowlists,
including `boot_install.py`, `prerequisites.py`, the supported Ubuntu profile,
[OPERATOR.md](OPERATOR.md) and prerequisite documentation. The manifest, not a
prose file count, is the inventory for a specific artifact. Extracted-artifact tests cover these imports,
profile loading and the public boot plan. A checkout without manifest remains an
actionable incomplete step. Future runtime modules/policies require synchronized
allowlist updates; unknown manifest members fail closed. This integration does
not qualify prerequisite acquisition or invent an installation identity marker.

## Operator failure and SSH/direct Compose recovery

Failure returns nonzero with a redacted report and an explicit instruction to
keep Docker stopped and use SSH. The gate has no dependencies on SSH, Caddy,
Authelia, Homarr or Arcane and does not make boot enter an emergency target.
With the dependency enabled, do not bypass it simply to get the dashboard back.

After separately approved deployment, an operator can inspect without printing
secret content:

```sh
systemctl status wildstone-foundation-secrets.service docker.service
journalctl -b -u wildstone-foundation-secrets.service
systemctl cat docker.service wildstone-foundation-secrets.service
```

Keep Docker and Arcane fenced while inspecting required mounts, private file
ownership/modes, the existing host policy/ciphertext and independent age-key escrow.
Do not run initialization, generate replacement secrets, reseal, or remove
conflicting state as an automatic repair. Restore the correct existing custody or
resolve the specific mount/configuration conflict deliberately. Never paste a
private key, plaintext document or subprocess secret diagnostic into a ticket.

After custody is repaired and Docker is confirmed stopped, the operator may run
the installed helper directly as root with `python3 -I -B` to verify/reproject,
then reset failed unit state and explicitly start the gate followed by Docker.
If the oneshot is still active after manual runtime loss, explicitly stop it first
while Docker remains fenced. Re-read the gate result and effective dependency
before starting Docker. Direct Compose recovery then uses the existing canonical
`/srv/wildstone/config/projects/<project>/compose.yaml` and its `.env` file; it
requires neither a management UI nor SSO. An operator can deliberately remove the
Docker-wide dependency for unrelated-workload break-glass use, but that forfeits
foundation boot protection and must not autostart foundation containers without a
verified complete projection. There is no automatic bypass in this helper.

## Evidence and remaining qualification

```sh
python3 -B -m unittest bootstrap.tests.test_boot_install bootstrap.tests.test_install bootstrap.tests.test_foundation_boot -v
```

Tests use fake crypto, disposable files and offline `systemctl --root` enable
plus `systemd-analyze --root ... verify`; no manager is contacted and no service,
container, mount or VM is started. The offline fixture verifies the real mandatory
symlink and ordering graph, rejects a configuration-mount ordering cycle and
rejects a missing required gate. These are dependency-model checks, **not an
executed boot transaction**. Real SOPS/age acquisition, installed-unit behavior,
Docker restart-policy autostart, all five services after cold boot, and independent
SSH/direct Compose recovery require separate authorized isolated VM qualification;
offline checks alone do not satisfy the version-specific release acceptance gate.
