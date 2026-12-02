# ADR-W052 — Compose-first household platform

- **Status** — accepted direction, implementation pending
- **Date** — 2026-11-30
- **First milestone** — [#359](https://github.com/Wildstone-Systems/wildstone-homelab/issues/359)
- **Supersedes** — [ADR-W050](ADR-W050-multi-node-runtime-kubernetes-engine-host-providers-editions.md) for the standard deployment architecture. [ADR-W051](ADR-W051-failure-domains-and-recovery.md) remains historical design input.
- **Product contract** — [Compose-first product and installer contract](../design/compose-first-product-and-installer-contract.md)

## Decision

Wildstone has one standard deployment model: Docker Engine and the Docker
Compose plugin on Ubuntu Server 24.04. Start with one host and add independent
Docker hosts as needed. Each stack has one designated host, recorded with its
Compose configuration. Recovery onto another host is an operator-directed
restore. K3s, Longhorn, Helm, Flux, Rancher, and automatic cross-host failover
are outside the product scope.

Wildstone owns the household dashboard, central service wiring, initial
setup, curated app definitions, and recovery procedures. Start the household
dashboard with Homarr and add integrations through upstream app APIs when
there is a demonstrated household need. Arcane is the infrastructure console
for operators. This consolidation removes the need to maintain Wildstone
views for routine container and stack administration.

The product combines a homelab foundation, a simple household hub, and later
approved agent integrations. The standard foundation is Caddy, LLDAP,
Authelia, Homarr, and Arcane. It is private-LAN-first, optionally reachable
through Tailscale, and uses split DNS for owned domains. The default household
URL is `wildstone.home.arpa`; applications receive their own subdomains.

| Responsibility | Owner |
| --- | --- |
| Primary host setup and adding hosts | Wildstone configures Docker and Compose, validates storage and mounts, installs the core stacks, and guides Arcane enrollment. |
| Household dashboard and central services | Wildstone supplies Caddy, Homarr, private routing, and shared sign-in through Authelia/LLDAP where supported. Applications own their data and permissions. |
| Stack definitions and placement | Local Git holds pinned Compose definitions and explicit host assignments. An operator deploys the reviewed revision using Compose. |
| Routine operations | Arcane Manager and agents provide health, logs, and stack operations. SSH and Compose provide direct operator access. |
| Persistent storage | Local disks hold app state. A NAS can provide bulk libraries. Validate required mounts before starting dependent services. |
| Backups and recovery | Wildstone documents app-consistent exports, encrypted off-host backups, independent key custody, and a tested manual restore. |

## Deployment and authority

The primary host starts with the dashboard and a privately reachable Arcane
Manager. Additional hosts run Docker Compose locally and enroll an Arcane
agent. Keep household and admin access separate. Treat access to a rootful
Docker engine as host-level authority. Test a direct SSH/Compose recovery
path that works with Arcane and shared SSO unavailable.

Local Git is authoritative for Wildstone-managed definitions, explicit host
assignment, and adopted local changes. Wildstone-managed releases use
immutable image references. Deployment secrets are encrypted with SOPS and
age; plaintext never enters Git, and the age identity is escrowed outside the
host and ciphertext it unlocks.

Arcane is a full administrator workspace, not a read-only console. An
administrator may create, import, edit, deploy, and redeploy stacks. Stacks
created in Arcane remain user-managed unless explicitly adopted. When an
administrator changes a Wildstone-managed stack, Wildstone marks it modified
and never silently overwrites it; the administrator can keep, adopt, diff, or
deliberately reset the definition. Leave automatic image updates and Git
write-back disabled for managed stacks unless a later decision defines them.
Adding a Git server or scheduled deployment reconciliation requires a
separate decision based on an observed need.

Application state defaults to `/srv/wildstone`; optional NAS mounts hold bulk
media. Off-host backup configuration is recommended but does not block the
first installation. Wildstone reports recovery incomplete until a destination
and restore have been verified.

The dashboard can link to the private Arcane console for operators. Household
integrations use application APIs. For [#339](https://github.com/Wildstone-Systems/wildstone-homelab/issues/339),
begin infrastructure diagnostics with a dedicated read-only Arcane API
credential. A later restart proof requires an authenticated human approval
bound to one operation and target, a separate narrowly scoped executor
credential, and a recorded result. Keep write credentials outside the agent
runtime. Native MCP support is optional because Arcane's REST API is sufficient.

## Delivery

1. **Prove the two-host baseline ([#359](https://github.com/Wildstone-Systems/wildstone-homelab/issues/359)).**
   Bring up Homarr and Arcane on a fresh primary host, deploy Audiobookshelf
   from Git, enroll a second host, and restore Audiobookshelf there from an
   off-host backup with the original unavailable. Verify app state, media
   access, DNS cutover, and recovery with only one writer. Record recovery
   time and backup age.
2. **Build out the household services.** Qualify routing and sign-in,
   add curated stacks incrementally, and test recovery for the dashboard,
   identity, and Arcane itself. Exercise the operator path while Arcane
   is unavailable. Evaluate household and Butler integrations after
   the foundation is proven.
3. **Consolidate after validation.** Review what remains useful in the
   Console, Keystone, Wardstone, and the earlier installer. Extract only
   the useful pieces with independent tests. Retire superseded components
   in separate changes after replacement and recovery evidence exists.

The K3s implementation series (#341–#349) and K3s-specific parts of the
reset audit (#352) are historical planning input. Reuse workload placement,
backup, security, and dependency findings where they still apply.

## Tradeoffs

Explicit host placement keeps the deployment understandable and each stack
portable with standard Docker tools. It also makes host failures an operator
task. Stable service names and repeatable restore procedures reduce that
cost. Hosting shared services on one machine makes that machine a shared
failure point, so give the core services an independent backup and recovery
path. Arcane cuts UI maintenance while adding a privileged service whose
access, upgrade, and recovery must be managed.

References: [Docker Compose production guidance](https://docs.docker.com/compose/how-tos/production/),
[Arcane remote agents](https://getarcane.app/docs/remote/agents),
[Arcane REST API](https://getarcane.app/docs/reference/api),
[Docker socket access](https://getarcane.app/docs/security/socket-proxy).
