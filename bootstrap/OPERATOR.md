# Basic foundation operator runbook

This is the archive-local walkthrough for the basic CLI installer. It deploys
Caddy, LLDAP, Authelia, Arcane and Homarr; **account setup PENDING** is expected.
It does not create personal accounts, grant groups, claim Homarr, seed boards or
prove household SSO. Custom dashboard setup is later work. Keep native initial
setup on a trusted private LAN; never publish unclaimed administration online.
Development archives (`wildstone-development-*`) are not qualified published
installers. Explicit foundation alpha archives use `wildstone-foundation-*` and
schema-2 product/tag/version/source identity, but the name alone is not evidence.
Passing local tests or offline boot checks does not establish clean-VM or reboot
qualification.

The streamlined setup described here applies to a new reviewed candidate, **not**
the immutable `foundation-v0.1.0-alpha.1` assets. Do not reuse the old alpha command
expecting these changes; obtain the maintainer's newly pinned, checksum-verified
candidate and its explicit qualification status. Never overwrite old release assets.

## Safe terminal design preview (no installation)

From the verified extracted candidate, without sudo:

```sh
python3 -B -m bootstrap.install --preview
```

This exercises the actual standard-library presenter: Wildstone welcome, spaced
review summary, one explicitly **SIMULATED** elapsed heartbeat and a sample
handoff. All example addresses and completion statuses are simulated, not an
observation of your host. It does not inspect host prerequisites, ask for input,
record approval, download, probe the network or write files. `-B` prevents Python
bytecode caches. `--preview` is mutually exclusive with `--plan` and `--setup`;
`--policy` and `--details` are setup-only. No root or installed runtime is needed.

In actual `--setup`, named stages appear before synchronous operations. Every
10 seconds a running operation emits elapsed time, **not** a percentage, an ETA
or unverified per-service readiness. The operation keeps its existing timeout;
only the display heartbeat runs in a thread. It stops/joins before consent,
ambiguous LAN selection or private credential input and on failure/interruption.
A completion line means that stage's existing call/readback returned, not that
accounts, client DNS/trust, cold boot or restore have been qualified. Failures
retain the last verified effects and require inspection, not reset or auto-retry.
Plain/non-TTY, `TERM=dumb`, `NO_COLOR` (even empty), and narrow terminals are
supported without ANSI cursor animation. Technical package inventory remains in
`--setup --details`; never record a private credential reveal for UI review.

Preview and fixture/extracted tests are **not** live installation qualification.
Do not rerun installation, restart Docker or reset an existing working host just
to inspect this design. Live installation and cold-boot trials require separate
explicit authorization and an appropriate isolated target.

## 0. Obtain a verified, pinned alpha (only after release acceptance)

The intended first tag is `foundation-v0.1.0-alpha.1`. These commands describe
that exact version; they are **not a claim that it is published or ready now**.
Before installation, require the maintainer's persistent verification record for
this tag: candidate and fresh published acceptance must both show KVM PASS,
reboot and cleanup, the same archive digest, exact merged source commit, driver
identity and run/attempt URLs. Compare the record with the release assets and
manifest. Missing/failed evidence means stop. A checksum is integrity evidence,
not a signature or proof of provenance; trust the repository/release channel
separately. Never substitute a development snapshot, moving latest URL, or an
archive rebuilt after acceptance.

On the intended clean host, using GitHub CLI and ordinary checksum/tar tools:

```sh
mkdir -m 700 wildstone-foundation-download-alpha.1
cd wildstone-foundation-download-alpha.1
tag=foundation-v0.1.0-alpha.1
archive=wildstone-foundation-0.1.0-alpha.1.tar.gz
gh release download "$tag" --repo Wildstone-Systems/wildstone-homelab \
  --pattern "$archive" --pattern "$archive.sha256"
sha256sum --check "$archive.sha256"
# Continue only after the digest matches the trusted verification record.
tar -xzf "$archive" --no-same-owner
cd wildstone-foundation-0.1.0-alpha.1
```

The foundation alpha is an explicit prerelease, never latest; the legacy release
selection remains separate. Do not use the legacy installer for this foundation.
Follow the plan and separately approved setup below from the verified extraction.

## 1. Inspect and approve basic deployment

Use supported clean Ubuntu Server 24.04 LTS x86-64, working SSH/console access,
reviewed storage/network/time and an interactive private root terminal. Verify
the archive's external checksum and release provenance before extraction. Internal
checksums alone are not authentication. Do not run from an incomplete checkout.
From the verified extracted archive root:

```sh
python3 -B -m bootstrap.install --help
python3 -B -m bootstrap.install --plan
sudo python3 -B -m bootstrap.install --setup
```

`--plan` only describes scope; it does not inspect the host. `--setup` uses the
bundled Ubuntu policy; `--policy /path/to/reviewed-policy.json` remains an optional
reviewed override. Normal setup discovers the active private LAN and a routing
subnet; it never asks you to type an address, CIDR, UID/GID or operation hash.
If multiple active private default-route addresses exist, choose a numbered LAN
candidate. Unknown or conflicting network facts stop installation with a reason;
there is no guessed address or networking-expert questionnaire fallback.

Read the short summary and answer **yes** only when intended:

1. **Prerequisites**, only when something is missing: approved new packages and
   pinned tools, with no upgrades/removal or replacement of supported software.
   Signed metadata inspection can use network/private scratch before approval;
   package maintainer scripts can start Docker. Already acquired prerequisites
   are verified/reused without another acquisition prompt. See
   [PREREQUISITES.md](PREREQUISITES.md).
2. **Foundation deployment**: digest-pinned image downloads/cache growth (unknown
   size), canonical configuration/technical keys and secret custody, five-service
   startup and the required boot gate. The summary covers root authority, LAN
   ports, host-root-equivalent Arcane access, storage and boot effects. No further
   normal stage approvals are required while the reviewed plan stays unchanged.
   Optional private credential `reveal` prompts remain separate explicit consent.

`--setup --details` additionally displays private technical inventory and exact
plans; it does not change consent or weaken checks. Operation IDs/digests stay
internal and are still checked by every mutation adapter. Source/bundle changes,
network changes before preparation/network creation, or changed captured secret
custody/public CA stop continuation instead of inheriting stale consent. Newly
generated custody/CA evidence is captured only after this run's approved preceding
stage verifies successfully. No universal yes-for-all shim is used.

An existing matching preparation instead offers **Verify and continue this existing
prepared installation (yes/no)?** Before that prompt, setup verifies the exact
installation receipt, current source-generated configuration/settings, ownership,
SOPS/age custody and complete same-boot secret generation. Those existing bindings
are frozen before consent and checked again before subsequent effects. Continuation
does not call preparation, regenerate keys, reproject secrets or rewrite the receipt.
Decline/cancellation preserves preparation without starting services. Missing runtime
generation after a reboot, changed/foreign configuration or custody, and missing or
conflicting receipts refuse: this is not repair, adoption or an upgrade/migration.
The identity-only installation receipt is not historical source-commit evidence;
compatibility means exact canonical installed configuration against this verified
bundle, not permission to reinterpret an incompatible source/version record.

Release-owned application directory policy is **10001:10001** for Caddy and
Caddy/Arcane durable directories, not the operator login identity. The installation
root stays root:root; no OS accounts/groups or login homes are modified. Existing
OS accounts/groups with the reviewed service IDs cause refusal, never an implicit
access grant or an arbitrary substitute ID. Arcane's
supported runtime identity remains root to consume root-owned private secrets;
its direct Docker socket is already host-root equivalent. Automatic subnet
candidates are `10.71.0.0/24` through `10.71.15.0/24`, checked against all observed
IPv4 route tables, local address prefixes and Docker IPAM allocations. Existing
exact release-owned routing networks may be reused, never silently adopted.

Network approval covers IPv4 ingress, all observed IPv4 routes/address prefixes and
Docker network identity, ownership and IPAM. On proven Docker built-in/foundation
bridge links only, actual link-scoped IPv6 link-local addresses and kernel carrier
transitions are not routing authority. This permits the transient digest helper's
delayed `docker0` link-local address and ordinary service endpoint lifecycle. Global
IPv6 addresses, unexpected masters/interfaces, IPv4 changes and new routes remain
guarded; no IPv6 routing or exposure is authorized by this IPv4-only installer.

Internal stages remain `prepare`, `start`, `start-arcane`, `start-homarr` and
`install-boot`; these are not words you need to transcribe. Boot installation is
required for basic completion and enables the verified fixed secret gate offline;
no Docker restart or reboot occurs now. A development checkout without the full
manifest/checksum closure is refused before deployment approval/effects.

No automated Owner/Homarr commissioning confirmation belongs to this public flow.
`BASIC-DEPLOYMENT-READY` means this run verified the basic deployment, not personal
account setup, client DNS/trust, off-host recovery or a release cold-boot test.
Exit 0 can also mean help/preview or cancellation before installed changes: read
the summary, not just the exit code. Exit 1 is refusal/failure/uncertainty, 2 is
invalid invocation or missing root/terminal, and 3 leaves approved partial work
in place. No automatic rollback, reset or retry follows.

## 2. Open the IP launchpad, then prepare named application access

Open the exact `http://<detected-private-IP>/` address printed by installation
from a device on the same trusted LAN. The read-only launchpad shows the exact
manifest-derived A records plus **Open Homarr** (`https://wildstone.home.arpa/`)
and **Open Arcane** (`https://arcane.wildstone.home.arpa/`) links. Both named
applications use canonical Host/SNI on TCP 443 at the confirmed RFC1918 ingress;
numeric HTTPS and TCP 8443 are not application paths. OIDC commissioning is not
required, but client DNS and private-CA trust are application prerequisites.
The HTTP page accepts no credentials and does not assert current service health.

The installer-generated dnsmasq fragment is
`/srv/wildstone/config/platform/caddy/dnsmasq.conf`. Generation does
not configure any router, resolver, DHCP client or tailnet. For LAN clients,
install the exact records on the household resolver and distribute that resolver
through DHCP, or use router conditional forwarding for only the selected suffix.
For remote clients, Tailscale can use restricted nameserver forwarding for the
same namespace; MagicDNS does not accept arbitrary application A records. Choose
later between identical LAN answers plus a qualified subnet route, or separate
LAN/Tailscale views generated from the same manifest. Current Caddy binds only
the RFC1918 ingress, so returning a Tailscale IP does not make Caddy listen there.
Direct Tailscale ingress needs separately approved explicit bind/firewall/ownership
work. Inspect existing DNS ownership, ACLs, resolver reachability, loops, exit-node
behavior and overlapping remote subnets before changes.

### Trust the correct private CA before entering credentials

The application links are HTTPS with a server-local CA, not publicly trusted
certificates. A browser warning is expected until your client trusts that CA.
This is a **client trust gate**, separate from the DNS gate. Do not disable HTTPS,
secure cookies, origin checks or certificate validation to get past it.

1. Keep the **Public root CA certificate SHA-256** printed by the installer in
   your trusted private terminal. It is the X.509 DER certificate fingerprint,
   not the SHA-256 of the PEM text file. If that trusted value is unavailable,
   stop and obtain it through a trusted console/operator channel.
2. Use **Download public root CA certificate** on the launchpad. Only
   `/wildstone-local-root.crt` is served; private keys and state are never exported.
   HTTP alone cannot authenticate the download. On a client with OpenSSL:

   ```sh
   openssl x509 -in wildstone-local-root.crt -noout -fingerprint -sha256
   ```

3. Compare the hexadecimal fingerprint with the installer value (OpenSSL may add
   colons/use uppercase). Only after an exact comparison, import the public CA
   into your operating system/browser's trusted certificate authorities using
   that client's supported certificate settings. Trust stores differ by client;
   installing it in one browser does not prove another device trusts it.
4. Reopen the two named HTTPS links. Require a valid certificate for each
   canonical hostname with no trust/name warning before typing passwords. The
   installer verifies deployment health using explicit ingress plus named Host/SNI;
   it does not verify your client's DNS or trust setup.

HTTP only serves GET/HEAD on the exact approved IP's normalized root and public
certificate path. Unknown hosts, other paths and credential-bearing methods
remain 404. No directory browsing is enabled. The existing loopback health
endpoint and private LDAP/Docker boundaries remain unchanged.

### Existing prepared installations: no automatic migration

This changes canonical Compose/environment and Caddy bytes, including Homarr's
authentication profile. Existing prepared state must match exactly or installation
refuses without rewriting configuration, data, custody or receipts. Do not rerun
this candidate over an incompatible working VM. A separately authorized
**fresh VM** is needed for installer qualification; any separately approved
operator correction of a working VM is not automatic installer migration.
Old published releases and their pasted commands remain immutable.

### Optional later: hostname/OIDC commissioning

`commissioned-oidc` is an explicit internal settings profile for the parked
commissioning seam, not the public basic setup default. It retains the reviewed
hostname/OIDC routes and credential custody. Changing a prepared installation's
profile is a conflicting configuration, never automatic adoption or an updater.
Basic `hostname-native` Homarr uses local credentials; its native administrator and
household users are managed manually in Homarr, not in LLDAP.

## 3. Retrieve Arcane credentials privately, with consent

Use only a private, nonrecorded controlling terminal. The installer asks explicit
consent: type `reveal` at the `/dev/tty` prompt to display the native initial
password there, or skip. Secrets never belong in stdout/stderr capture, chat,
Git, URLs, process arguments or environment. Terminal recording/scrollback is
outside the installer's control. Arcane username is `wildstone-operator`; sign
in at its HTTPS URL and perform the native forced first-password change.
Administrator authentication remains untested by installation.

If reveal was skipped, the root operator can deliberately retrieve it later from
a private local-console/TTY session (SSH is optional; do not record or redirect it):

```sh
sudo sh -c 'cat /srv/wildstone/platform/arcane/data/initial-admin-password > /dev/tty'
```

This is opt-in secret disclosure, not a reset command. Existing accounts use their
current password; absence/staleness of this bootstrap file is not permission to
regenerate credentials or change the database. Arcane's direct rootful Docker
socket makes its administrator host-root equivalent. It is separate from
household membership and is not contained by Caddy or a read-only project bind.

## 4. Optional later: private LLDAP administration

This is not needed for native Homarr or Arcane access. For separately authorized
identity commissioning, obtain a **runtime-discovered and verified** private SSH forwarding command.
It inspects the canonical running LLDAP container and verifies its actual UI
endpoint. Docker internal-network publication can suppress the nominal host
loopback binding: do not assume the SSH destination is `127.0.0.1:17170` on the
server. The displayed command has this shape (not a literal runnable endpoint):

```text
ssh -N -L 127.0.0.1:17170:<verified-container-address>:17170 SSH_USER@<reviewed-ingress>
```

Replace `SSH_USER` with your authorized SSH login, use the displayed verified
container address/ingress, and run the tunnel on your client. Open
`http://127.0.0.1:17170` on that client; keep the tunnel loopback-only and close
it after use. Container addresses can change: rediscover and verify after
recreation, never reuse a guessed/stale address. If discovery or authentication
fails, stop and inspect over SSH; do not expose a new public directory route or
rerun installation solely to obtain a tunnel.

LLDAP's technical username is `admin`. Accept its separate private `reveal`
prompt if desired, or deliberately retrieve the existing technical bind password
through a private root terminal:

```sh
sudo sh -c 'cat /run/wildstone/secrets/current/identity/lldap-bind-password > /dev/tty'
```

Preserve this technical bind credential; it also serves Authelia. Do not rotate it
casually in the UI or confuse it with a personal account. Use LLDAP's native UI
to create your personal user and the `wildstone_owners` group/membership as needed
for the prepared Homarr OIDC admin mapping. Choose personal passwords privately.
The installer has not created these people or granted household authority.

## 5. Complete Homarr native setup

After verifying client CA trust, use **Open Homarr** on the launchpad at
`https://wildstone.home.arpa/`. Choose **Get started**, create your administrator
with a private local password, and finish Homarr's native first-board wizard.
No directory user/group or Authelia login is required in basic `hostname-native`.
If onboarding was already claimed,
use the existing administrator and preserve state; do not force a fresh claim.
Account/SSO proof and any board/link/ACL customization are operator commissioning,
not installation success. A custom built-in dashboard is not delivered by this
basic flow. Verify household permissions separately before inviting other users;
Arcane always keeps its independent local login.

## 6. Boot, recovery and refusal/rerun limits

[BOOT.md](BOOT.md) describes the fixed gate, exact custody, offline installation,
interruption limits and SSH recovery. The enabled required dependency reprojects
existing encrypted secrets before Docker starts; it does not create new keys,
repair configuration or perform account onboarding. Offline unit verification is
not reboot qualification. Do not restart Docker or reboot a shared host merely
to test it; cold-boot acceptance belongs in an authorized disposable VM.

For read-only SSH diagnosis:

```sh
systemctl status wildstone-foundation-secrets.service docker.service
journalctl -b -u wildstone-foundation-secrets.service
systemctl cat docker.service wildstone-foundation-secrets.service
```

Gate failure leaves Docker startup blocked. Keep Docker stopped, inspect required
mounts, ownership, the existing ciphertext/key and the installed trusted release.
Never bypass the gate to recover the UI. Do not clear/reproject live bind-mounted
secrets; stop/fence affected containers first under deliberate operator approval.
Stop Arcane and verify it stopped before custody/reset/restore. Direct Compose
uses `/srv/wildstone/config/projects/<project>/compose.yaml` and its `.env`;
SSH and Compose recovery require neither Caddy, Authelia, Homarr nor Arcane.
Review the exact project before any state-changing Compose command.

Back up configuration Git/SOPS ciphertext, durable application state and Arcane
state with separate custody; escrow the age identity independently off-host.
Do not back up `/run` plaintext as ordinary data. Recovery remains incomplete
until off-host backup and a demonstrated restore; this runbook is not proof of a
site-loss drill or an automatic restore/reset procedure.

On refusal/interruption, preserve all existing data and read the last verified
stage. Acquired packages/images and partial own files can remain. Matching state
may be verified/reused, but this is not arbitrary resume or repair: a root created
without its verified installation receipt, changed configuration, partial trusted
release, foreign ownership, unexpected files, unit overrides or dependency
collisions require diagnosis. No credential rotation, identity regeneration,
project adoption or cleanup is implicit. Never delete receipts to force a rerun.
Parked commissioning utilities can refuse both pending and completed receipts
before HTTP because pinned Homarr reads can repair state; refusal is not successful
idempotency. They are not public basic-install gates. Follow private recovery
evidence after ambiguous writes and seek review rather than replaying them.
