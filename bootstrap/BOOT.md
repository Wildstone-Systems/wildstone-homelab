# Fixed foundation boot secret gate (not deployed)

This slice supplies a helper and unit **template**, not an enabled installation.
There is **no current boot/reboot qualification**. No installer/CLI/startup wiring,
Docker configuration, live unit, VM or household host is changed here. A later
approved installer slice must install the trusted runtime closure, render and
explicitly enable the unit, inspect the effective Docker dependency graph, and
qualify a cold boot on the supported disposable Ubuntu VM before advertising
reboot-safe installation.

## Fixed custody contract

`foundation_boot.py` reads only the existing foundation profile:

- repository: `/srv/wildstone/config`;
- ciphertext: `secrets/foundation.sops.json` (the only secret document);
- existing identity: `/var/lib/wildstone/custody/age.key`;
- ephemeral projection: `/run/wildstone/secrets/current` ->
  `generations/<24 lowercase hex characters>`.

The helper reuses `secret_custody.Layout`, `verify_repository`, the custody
schema parser, and `project_document`. Every decryption must contain exactly the
14 `foundation.SECRET_PATHS` artifacts: twelve under `identity/` and two under
`arcane/`. It never generates an identity, secret, signing key or digest; never
reseals ciphertext; never initializes Git; and creates no new durable receipt or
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
The unit runs `/usr/bin/python3 -I <release>/bootstrap/foundation_boot.py`,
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
the installed helper directly as root with `python3 -I` to verify/reproject,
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
python3 -m unittest bootstrap.tests.test_foundation_boot -v
```

Tests use fake crypto, disposable files and offline `systemctl --root` enable
plus `systemd-analyze --root ... verify`; no manager is contacted and no service,
container, mount or VM is started. The offline fixture verifies the real mandatory
symlink and ordering graph, rejects a configuration-mount ordering cycle and
rejects a missing required gate. These are dependency-model checks, **not an
executed boot transaction**. Real SOPS/age acquisition, installed-unit behavior,
Docker restart-policy autostart, all five services after cold boot, and independent
SSH/direct Compose recovery still require isolated VM qualification after the
runtime-testing pause is lifted.
