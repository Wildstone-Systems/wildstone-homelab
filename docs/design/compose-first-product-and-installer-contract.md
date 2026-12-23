# Compose-first product and installer contract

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
Homarr's basic profile uses native credentials at
`https://wildstone.home.arpa`; it does not require LLDAP/OIDC commissioning.
Arcane uses its independent local administrator at
`https://arcane.wildstone.home.arpa`, with OIDC disabled. The numeric HTTP ingress
is a credential-free launcher/public-CA handoff; clients must separately resolve
the named routes and trust the independently verified private CA. Numeric HTTPS
and TCP 8443 are not application access paths. `commissioned-oidc` remains an
explicit optional/future profile, never an automatic migration. No automated
application login is required by basic deployment.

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


Status: accepted product contract for ADR-W052 and issue #359.

## Product promise

Wildstone Homelab is an opinionated infrastructure-as-code distribution for a household homelab. It combines three layers:

1. **Homelab foundation** — Docker Compose, private networking, routing, identity, storage and recovery.
2. **Household hub** — a simple Homarr landing page for family services, inspired by a dedicated household display rather than an infrastructure console.
3. **Agent integration** — later, approved agents connect household services and perform bounded actions. Agent runtime work remains in #339 and is not part of #359.

Wildstone installs and wires established upstream services. It does not build another container orchestrator or duplicate application business logic.

## Supported first profile

- Ubuntu Server 24.04 LTS on x86-64.
- One primary Docker host, with independent Docker hosts added later.
- Docker Engine and the Docker Compose plugin are the permanent deployment model.
- Private LAN access by default.
- Optional Tailscale remote access.
- Owned domains use split DNS.
- Homarr is available at `wildstone.home.arpa` by default. Applications use subdomains such as `books.wildstone.home.arpa`.
- Caddy is the foundation reverse proxy. Application containers are not exposed directly unless explicitly configured.

## Mandatory foundation

The first successful installation brings up:

- Docker Engine and Docker Compose;
- Caddy;
- LLDAP;
- Authelia with OIDC support;
- Homarr;
- Arcane Manager; and
- the local Wildstone configuration repository and recovery metadata.

The installer creates the first Owner. Additional household members are managed later. Household access and Arcane administrator access are separate authority classes.

Backups are not required to finish installation. Wildstone must report recovery as incomplete until an off-host target is configured and a restore has been demonstrated.

Application state defaults to `/srv/wildstone`. NAS mounts are optional and intended primarily for bulk media.

## Application sources and unified custody

The [unified catalog project custody contract](../../catalog/README.md) is the
canonical operator contract. Every durable application definition lives at
`/srv/wildstone/config/projects/<project>`. The exact states are `managed`,
`modified`, `custom`, `dirty`, and `pending`; invalid or ambiguous observations
fail closed before any state. Publish, adopt, and reset are explicit actions,
not states, and adoption is never inferred.

The bundled, versioned catalog supplies reviewed Compose projects, immutable
image references, host requirements, persistent paths, routing, identity
integration where supported, health checks, and backup and restore guidance.
The production bundled catalog is catalog version 3 and contains Audiobookshelf
as its first reviewed application. Homarr remains a platform service rather
than a catalog application. Catalog browsing and installation UI remains
separate issue #390.

Arcane's canonical project bind is read-only and declares no `.git`, repository,
Git credential, private key, or repository write bind. That limits direct
declared bind authority only. Its writable rootful Docker socket remains
host-root-equivalent and can mount, read, or write any host path; it is not a
containment or security boundary. Operator trust plus stopping Arcane and
verifying it stopped is the writer fence before custody, reset, or recovery.
A change is preserved byte-for-byte until an administrator explicitly keeps it,
reviews bounded private diff evidence and publishes/adopts it, or performs an
exact deliberate reset. Publication never deploys or restarts containers and
never mutates application data; deployment requires separate approval.

Audiobookshelf catalog metadata declares the reviewed Homarr link and visibility
policy. The minimal application installer uses supported authenticated Homarr
OpenAPI REST endpoints to create or reuse the exact app and add one tile. It
never edits the Homarr database or replaces full board content. A durable
receipt makes normal reruns conflict-preserving and idempotent; after an unknown
item-POST outcome, the installer preserves prepared evidence and requires manual
recovery instead of risking a duplicate. Homarr remains a platform service, and
the future Catalog UI in issue #390 uses the same supported behavior.

## Configuration authority

- Local Git records canonical project configuration, explicit host assignment,
  image digests, required mounts, routing, backup metadata, and adopted changes.
- Beginners do not need to operate Git directly.
- Arcane may fully administer Docker. Access to Arcane or a rootful Docker engine
  is host-level authority and is restricted to administrators.
- SSH and direct Compose from the canonical path remain independent break-glass
  paths when Arcane, Homarr, identity, or Caddy is unavailable.
- The bundled catalog is available without a live GitHub dependency during
  ordinary operation. Private catalogs are deferred.
- The Caddy public root may be referenced; its private key never crosses the
  Caddy custody boundary.

## Secret custody

Wildstone uses SOPS with age for deployment secrets:

- plaintext secrets never enter Git;
- encrypted secret documents may be versioned locally;
- decryption happens only on the intended host;
- plaintext output is stored only in permission-restricted runtime files and is never logged;
- missing secrets fail visibly;
- the age identity and recovery instructions are escrowed independently from the host and encrypted data they unlock; and
- recovery must work without Arcane, Homarr, Authelia or an external secrets server.

Vaultwarden is not a deployment secret backend and is not part of the initial catalog.

## Terminal installer experience

The first installer is a resumable terminal wizard. A browser installer is deferred.

1. **Welcome** — Create a household, add a host, or restore. Issue #359 proves create and add-host; restore becomes complete with the recovery proof.
2. **Read-only preflight** — Ubuntu and architecture, CPU/RAM/disk, Docker/Compose, ports, network, DNS/time, existing installation, storage paths and required mounts. No mutation occurs.
3. **Household** — household name, stable ID, time zone and first Owner.
4. **Networking** — LAN-only default, optional Tailscale, or an owned domain with split DNS.
5. **Storage** — `/srv/wildstone` by default plus optional NAS/media mounts and access policy.
6. **Plan review** — exact packages, services, ports, hostnames, paths, image digests, generated secrets and files. Mutation requires explicit confirmation.
7. **Foundation installation** — checkpointed stages that can safely resume. A failed stage retains diagnostics and never tears down working state automatically.
8. **First login** — print `https://wildstone.home.arpa`, the Owner username, and the separate Arcane administrator route.
9. **Optional applications** — choose catalog applications, host, mounts, routing and identity; render and validate Compose before deployment.
10. **Recovery status** — report whether backups and a tested restore are complete, without blocking initial use.

Rerunning setup validates and resumes or enters management. It never silently reinitializes identity, replaces data, formats disks or creates missing media directories.

## Safety requirements

- No automatic disk formatting or destructive rerun.
- No plaintext secrets in Git, logs, shell history or evidence artifacts.
- No mutable image tags for reviewed Wildstone releases.
- Required media mounts fail closed; Docker must not create an empty substitute directory.
- Stateful recovery permits only one writable application instance.
- DNS cutover follows source fencing and application-level restore verification.
- Uninstall preserves user data unless deletion is a separate explicit action.
- Exact OS, Docker, Compose and image versions are recorded in qualification evidence.
