"""Read-only foundation scope preview; installation is not implemented."""

import argparse


class _PlanParser(argparse.ArgumentParser):
    def error(self, message):
        # Invalid arguments may contain credentials: never repeat them.
        super().error('invalid arguments; use --help (no credentials accepted)')


def main(argv=None):
    parser = _PlanParser(
        prog='python3 -m bootstrap.install',
        description=(
            'Foundation plan-only preview: no host inspection or mutation. '
            'Installation and approval to apply are not implemented.'
        ),
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            'Foundation order: LLDAP -> Caddy -> Authelia -> Arcane -> Homarr\n'
            'Deployment requires Ubuntu Server 24.04 LTS x86-64, Docker Engine,\n'
            'Docker Compose, Git, SOPS and age; qualified storage/network/DNS/time\n'
            'and client CA trust. None are verified here. Use --plan for details.'
        ),
    )
    parser.add_argument('--plan', action='store_true', required=True,
                        help='inspect foundation scope only; not an executable deployment plan')
    parser.parse_args(argv)
    print("""Foundation scope preview (plan-only; not an executable deployment plan)
Preflight: NOT RUN. Services are not installed or verified by this command.
No packages, files, secrets, networks, accounts or containers are changed.
No credentials are accepted or generated. No approval to apply is recorded.

Prerequisites (NOT verified):
- Ubuntu Server 24.04 LTS, x86-64; operator with local root authority.
- Python 3 for this CLI; Docker Engine and Docker Compose plugin for deployment.
  Missing Docker is not a passed preflight; prerequisite installation is not implemented.
- Git, SOPS and age for local configuration and independently escrowed secret custody.
- Qualified CPU/RAM/disk, storage ownership, required mounts and installation identity;
  /srv/wildstone is the default state root. Never create substitute media directories.
- Confirmed private ingress address, available TCP 80/443 and loopback 127.0.0.1:17170,
  DNS for household/auth/Arcane names, synchronized time, and client CA trust.
- Reviewed configuration, complete secret projection and external wildstone-routing network.

Read-only host inspection is a separate existing command:
  python3 -m bootstrap.preflight --policy /path/to/qualified-policy.json
Policy thresholds and tool versions require qualification; checked-in fixtures are
not qualification authority. This preview never runs host probes or bypasses refusal.

Intended foundation dependency order (not shell commands):
1. LLDAP — platform/identity/compose.yaml; directory, loopback-only administration.
2. Caddy — platform/caddy/compose.yaml; private HTTPS routing and public CA root.
3. Authelia — platform/identity/compose.yaml; healthy LLDAP required, OIDC for Homarr.
   LLDAP and Authelia share one Compose project; this is not a second Compose model.
4. Arcane — platform/arcane/compose.yaml; separate local administrator;
   Docker socket access is host-root-equivalent, not household Owner authority.
5. Homarr — platform/homarr/compose.yaml; identity, routing and public CA trust required.
   Intended landing page: https://wildstone.home.arpa (not a readiness claim).
   Built-in private administration homepage/account/ACL setup is not implemented.

Installation, exact deployment plan review, explicit apply approval, safe resume,
first-account provisioning and final read-back are not implemented.
Recovery: incomplete until off-host backup and a demonstrated restore exist.
SSH and direct Compose recovery must remain independent of these services.
""")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
