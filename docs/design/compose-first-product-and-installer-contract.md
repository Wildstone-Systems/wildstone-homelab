# Compose-first product and installer contract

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

## Application sources and ownership

### Wildstone-managed applications

The bundled, versioned catalog supplies reviewed Compose projects, immutable image references, host requirements, persistent paths, routing, identity integration where supported, Homarr links, health checks, and backup and restore guidance.

Audiobookshelf is the first qualified catalog application. Immich, Jellyfin and Home Assistant are the next intended applications, but each enters the catalog slowly and only after its own install, persistence and recovery contract is proven.

### Arcane-local applications

Arcane is a full administrator workspace. Administrators may create, import, edit, deploy, redeploy and operate local stacks using Arcane's supported features.

Arcane-local stacks are not automatically promised Wildstone SSO, dashboard, backup, upgrade or recovery support. They remain separate unless an administrator explicitly adopts them into local Git or a future private catalog.

### Modified Wildstone applications

Arcane may modify a Wildstone-managed stack. Wildstone must detect divergence and label the stack modified. It must not silently overwrite local changes. The administrator may keep the local definition, inspect the difference, adopt it into Git, or deliberately return to the bundled baseline.

## Configuration authority

- Local Git records Wildstone-managed configuration, explicit host assignment, image digests, required mounts, routing, backup metadata and adopted local changes.
- Beginners do not need to operate Git directly.
- Git is not required for short-lived Arcane experiments.
- Arcane may fully administer Docker. Access to Arcane or a rootful Docker engine is host-level authority and is restricted to administrators.
- SSH and direct Compose remain independent break-glass paths when Arcane, Homarr or shared sign-in is unavailable.
- The bundled catalog is available without a live GitHub dependency during ordinary operation. Private catalogs are deferred.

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
- No mutable image tags for Wildstone-managed releases.
- Required media mounts fail closed; Docker must not create an empty substitute directory.
- Stateful recovery permits only one writable application instance.
- DNS cutover follows source fencing and application-level restore verification.
- Uninstall preserves user data unless deletion is a separate explicit action.
- Exact OS, Docker, Compose and image versions are recorded in qualification evidence.
