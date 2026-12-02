<div align="center">

# Wildstone HomeLab

**A household platform for your home server — built on tools you can trust.**

Guided host setup, shared services, and a household dashboard on
standard Docker Compose.

[![CI](https://github.com/Wildstone-Systems/wildstone-homelab/actions/workflows/ci.yml/badge.svg)](https://github.com/Wildstone-Systems/wildstone-homelab/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Wildstone-Systems/wildstone-homelab?include_prereleases&label=release)](https://github.com/Wildstone-Systems/wildstone-homelab/releases)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
![Status: Alpha](https://img.shields.io/badge/status-alpha-orange.svg)

[Status](#project-status) · [Install](#quick-start) · [Docs](docs/README.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

</div>

---

Wildstone sets up a household dashboard, central services, and curated
applications on standard Docker Compose. Start on one Ubuntu server and
assign apps to additional hosts as needed. Arcane is the private
administration console for those hosts.

## Project status

**Alpha.** [ADR-W052](docs/decisions/ADR-W052-compose-first-household-platform.md)
sets the Compose-first direction. The first milestone covers a fresh
install, a dashboard, two Docker hosts, and recovery of an app to a
replacement host. [Follow #359](https://github.com/Wildstone-Systems/wildstone-homelab/issues/359).

| Job | Owner |
|---|---|
| Host setup, curated app configuration, and recovery | Wildstone |
| Household dashboard and shared sign-in | Homarr, Authelia, and LLDAP |
| Running each app on its assigned host | Docker Compose |
| Infrastructure administration | Arcane, with SSH and Compose for direct access |
| Deployment definitions | Local Git |
| Bulk media and backups | Optional NAS and independent off-host backup |

The quick start below installs the previously published Linux/systemd
and Docker release. The Compose-first replacement is under development.

## Quick start

On a Linux host, run:

```bash
curl -fsSLO https://github.com/Wildstone-Systems/wildstone-homelab/releases/latest/download/install.sh && sudo bash install.sh
```

The installer:

- Verifies every download against the release's `checksums.txt`
- Asks you to accept the AGPL-3.0 licence
- Walks you through Docker, optional Tailscale, your account, time zone and services

**Requirements**

- Linux with systemd
- Docker on workload nodes
- On Proxmox: install inside a Linux guest (not on the Proxmox host)

Manual installs, extra nodes, version pinning and more:
[docs/install.md](docs/install.md).

## Documentation

| Guide | What's inside |
|---|---|
| [Architecture](docs/architecture/README.md) | **New architecture: boundaries and build–validate–retire strategy** |
| [Legacy inventory](docs/architecture/legacy-inventory.md) | Reference for selective reuse and post-validation consolidation |
| [Vision](docs/vision.md) | Why this exists |
| [Concepts](docs/concepts.md) | The mental model |
| [Install](docs/install.md) | Installing the current release |
| [Recovery](docs/recovery.md) | Recovery contract and total-host-loss runbook |
| [Threat model](docs/threat-model.md) | Trust boundaries and residual risks |
| [Decisions](docs/decisions/) | W-series ADRs (start with W052) |
| [Releasing](docs/releasing.md) · [Release contract](docs/design/management-release-contract.md) | How releases are cut and signed |
| [Glossary](docs/glossary.md) | Shared vocabulary |
| [Full index](docs/README.md) | Everything, with authority order |

## Published release ground rules

1. **No secrets in this repository, ever** — including test fixtures. CI runs a secret scanner on every push.
2. **No arbitrary shell in Wardstone.** "No arbitrary shell" is a property of the wire format, not a policy hope.
3. **Console, CLI and Butler use the same public API.** No private UI-only or AI-only endpoints.
4. **Infrastructure changes use Plans.** No Agent may approve its own Plan.
5. **Your deployment config stays local.** Never pushed to GitHub or any external service by default.

## Building the published release from source

Requires **Go 1.26+** and **Node.js** (for the Console).

```bash
# Go modules (workspace via go.work)
cd keystone && go build ./...   # also: wardstone/, cli/
```

```bash
# Web Console
cd console && npm ci && npm run build
```

CI runs `gofmt -l`, `go vet ./...` and `go test -race ./...` per module.

<details>
<summary><strong>Repository layout</strong></summary>

Everything below the first two rows is legacy architecture.

| Path | Contents |
|---|---|
| `bootstrap/`, `platform/`, `catalog/`, `recovery/` | **Compose-first architecture** — introduced in implementation slices ([contract](docs/architecture/README.md)) |
| `tools/architecture/` | Boundary checker for the new tree |
| `proto/` | gRPC + resource schemas — the shared contract |
| `keystone/` | Control plane: API, Plans, policy, Statefile, Butler |
| `wardstone/` | Typed host agent |
| `cli/` | `wild` CLI |
| `console/` | Web UI (TypeScript/React) |
| `charts/` | Helm chart for the Wildstone management release |
| `packages/` | Legacy app packages |
| `runtimes/` | Agent/worker runtimes |
| `scripts/` | Installer and release tooling |
| `testing/` | e2e harness, scrubbed fixtures, restore drills |
| `docs/` | Product docs and ADRs |

</details>

## Contributing

Issues and small PRs are welcome; for large PRs, please open an issue first.
See [CONTRIBUTING.md](CONTRIBUTING.md).

Found a vulnerability? Please report it privately — see [SECURITY.md](SECURITY.md).

## License

[AGPL-3.0](LICENSE). If you run a modified Wildstone as a service for
others, you owe them your source — that's the point.

The Wildstone name is not covered by the code license; don't ship a fork
under the same name.
