# Household commissioning after Compose installation

Status: operational guidance distilled from manual household deployment. This is
not proof of an automated installer, a new supported networking profile, or an
amendment to the [accepted product contract](../design/compose-first-product-and-installer-contract.md).
Installer/catalog development and additional migrations are separate work.

## Installation is not commissioning

Report these milestones separately, with outstanding actions and their owner:

1. **Deployed:** pinned containers exist with durable configuration and state.
2. **Reachable:** trusted HTTPS, login page and required assets work from a real
   client; the dashboard's own server can reach its health targets.
3. **Authenticated:** a real personal account completes the supported login flow.
4. **Authorized:** ordinary and privileged users can access only their intended
   applications, boards, libraries and calendar collections.
5. **Operational:** required integrations work; runtime management and restart
   behavior are verified without losing identity, state or storage bindings.
6. **Recoverable:** an off-host backup exists and a separate restore has succeeded.

A green container, HTTP 200, discovered issuer or rendered login form proves only
its own layer. Show `pending user action`, `blocked credentials`, `unsupported
integration` and `recovery incomplete` honestly. Stop adding applications when
unfinished account, integration, capacity or recovery work obscures readiness.
Backups need not block initial installation, but incomplete recovery must remain
visible rather than being treated as complete.

## Commission in dependency order

- Inventory the host and existing services before changing it. Record privately
  the actual runtime versions, Compose project ownership, listeners, routes,
  networks, mount sources, permissions, resource headroom and backup coverage.
- Bring up identity and private routing without changing existing application
  authentication. Preserve existing container identities/start times and routes
  across unrelated work; document any explicitly approved restart.
- Create the first personal account using confirmed username/email and a private
  password-setting flow. An account record without a password is pending, not a
  working identity. If the operator cannot complete password setup, pause the
  authentication cutover; never invent their password or reset existing users.
- Prove identity and authorization with a real account before switching clients.
  Connect one application at a time, preserving local emergency administrator
  access, existing users, libraries and playback/listening progress.
- Verify runtime management, configuration durability, capacity and recovery
  before expanding the household workload. Restoration/cutover requires its own
  plan; discovering a backup is not permission to restore it.

## Identity has three distinct responsibilities

- **LLDAP:** directory accounts, passwords and shared group membership.
- **Authelia:** authentication against the directory and OIDC for compatible
  applications. Authelia is not the LDAP server.
- **Homarr:** dashboard users, board permissions and navigation. Its local
  invitations create Homarr accounts, not directory accounts; it is not an OIDC
  identity provider or a directory user/group provisioning console.

For the OIDC path, connect Homarr to Authelia, which uses LLDAP; do not require a
second direct LDAP connection to Homarr. First-login creation of an application
user is not directory creation. Establish the groups claim and explicit Homarr
permission mapping; a default homepage is not an access-control boundary.
Use an ordinary household browser session to prove the private administrator
board cannot be opened by direct URL. Keep directory, household, application,
Homarr and host/Arcane administrator authority separate.

Use fictional group names such as `household_adults`, `household_children`,
`media_video_users` and `media_audio_users` in documentation. They are examples,
not auto-created production policy. Adult membership never implies administrator
rights. Directory admin membership must be an explicit separate grant.

Do not promise universal SSO. Verify the running application's exact release,
plugin ABI, maintenance status, supported callback/token settings and mobile
behavior. Do not force an incompatible plugin, upgrade a working service merely
to fit a plugin, or substitute proxy login for application authentication. Direct
LDAP can provide shared credentials but is not browser OIDC SSO. Preserve a
canonical HTTPS issuer; test its reachability and certificate validation from
each relying-party container before login. Do not weaken TLS or change the issuer
to an internal HTTP name to conceal a routing problem.

## Application access is not media authorization

OIDC permission to enter an application does not establish which content a user
may see. Do not assume either media application natively implements directory
roles or continuously synchronizes every permission from group claims.

- Jellyfin supports per-user library access and parental controls, including age
  ratings, unrated-content handling and tag restrictions. Verify group-to-policy
  behavior against the selected authentication integration before relying on it.
- Audiobookshelf supports library restrictions. Verify any finer content controls
  and OIDC permission mapping against the installed release; do not infer them
  from Jellyfin or a newer documentation page.
- Start child accounts with an explicit library allowlist rather than all-library
  defaults. A dedicated reviewed children's library is a simple boundary; ratings
  alone are unsafe when metadata is absent or wrong.
- Test allowed and denied content with a child account, including direct item
  access. Test new-account defaults and new-library behavior. Keep deletion,
  upload, download and administrator rights separately reviewed.
- Verify group removal and session revocation behavior. Existing application
  sessions may outlive a directory-group change; do not claim immediate revocation
  without proving it through that application's supported session controls.

## Browser links and dashboard checks are different paths

A browser can reach a private HTTPS service while the Homarr container cannot
reach the same hostname/port. Host-local Tailscale Serve URLs timed out from a
container in one manual deployment; this is an observed topology-dependent
failure, not a universal Tailscale limitation.

Keep the user-facing `href` on the approved HTTPS URL. Where necessary set a
separate `pingUrl` to a backend health endpoint reachable from Homarr. Diagnose
from inside Homarr, then verify Homarr's own status result, not merely host curl.
Prefer application health endpoints over a proxy-only liveness page; green
means that check passed, not that login, playback or upstream integrations work.

Grant only the network access required for these checks. Use durable, explicit
Compose network declarations and unambiguous service names; do not persist
container IPs. Preserve the intended default gateway when adding networks, and
verify the installed Engine/Compose supports any gateway-priority setting. A
hot network attachment alone is not a reboot/recreation configuration. Never
publish new host ports, attach a Docker socket, disable TLS or broadly open a
firewall merely to turn an indicator green.

When Tailscale Serve already provides approved private HTTPS, preserve the route
map and confirm Funnel is not inadvertently enabled. This manual access model
must not silently replace the product's accepted LAN/Caddy defaults. Cookie scope
is by hostname, not port: use distinct cookie names for applications sharing a
host and inspect exact callbacks and forwarded scheme/host through trusted
proxies. Do not announce a URL ready before remote page and asset checks pass.

## Future per-application names and split DNS

Port-based HTTPS on a single Tailscale device name is a useful bootstrap, not the
preferred final address scheme. Plan distinct canonical HTTPS hostnames per
application, without visible nonstandard ports. Password managers may suggest
credentials across ports on the same hostname, and cookies are not isolated by
port. Separate hostnames improve separation, but related-domain password matching
and broadly scoped cookies still need deliberate configuration.

For an owned domain, fictional names such as `home.example.com`,
`watch.example.com`, `books.example.com` and `auth.example.com` can route through
Caddy on standard HTTPS. Keep one canonical hostname per application for both LAN
and remote clients. Plan split DNS so home clients resolve the private LAN ingress
and remote Tailscale clients resolve a reachable tailnet ingress. DNS only selects
an address: routing, firewall policy, tailnet access controls and proxy listeners
must also permit the intended path. Account for a phone using Tailscale while at
home, DNS precedence, resolver reachability and failure behavior; qualify both
paths rather than assuming network location chooses the correct answer.

MagicDNS automatically names tailnet devices, not arbitrary application aliases
beneath one device name. A new alias or CNAME does not extend the existing device
certificate to another hostname. Select DNS ownership, certificate issuance and
renewal, and private ingress together. DNS-based certificate validation can enable
publicly trusted certificates without public inbound application access; protect
the DNS credentials and account for certificate-transparency disclosure of issued
names. Never enable Funnel or publish applications merely to obtain certificates.

Choose stable names before OIDC client configuration where practical. An approved
later transition must update application public URLs, exact OIDC issuer/callbacks,
proxy headers/cookie settings and Homarr links/checks coherently. Keep the old
routes during the approved transition where safe, but do not assume redirects
preserve issuer identity or registered callbacks. Test trusted HTTPS, real login,
mobile/native clients, dashboard health and rollback on LAN and over Tailscale
before withdrawing old access.

This is future planning, not an implemented DNS configuration or an expansion of
the accepted networking support contract. Do not deploy a resolver, change router
DNS, register a domain, replace the issuer, or remove working port-based routes
without a separately reviewed plan and approval.

## Household navigation and calendar commissioning

Separate household navigation from infrastructure administration. A household
request application can belong on the family board while approval and download
management remain restricted; board placement does not set application roles.
For an owner's combined board, reuse application links rather than duplicating
application identity. Test mobile layouts for readable titles and non-overlapping
placements while preserving desktop layouts and existing board content.

Use supported Homarr APIs for additive dashboard configuration and read back the
exact changed resources. Preserve unrelated tiles, layouts and permissions; do
not edit Homarr or Arcane databases. Give automation only the required API
permissions and rotate temporary onboarding keys through a secure handoff.

Treat calendar storage, a CalDAV editing client and a read-only agenda widget as
separate capabilities. Prove actual collection discovery, event creation and
private/shared permissions with household accounts. IMAP supplies mail, not
calendar synchronization; an ICS import is not two-way sync. Prefer maintained
applications before restoring historical custom UI code. Native CalDAV clients
need a supported non-interactive authentication path, not an interactive browser
forward-auth redirect.

## Storage, state and runtime management

- Discover actual mounts before configuring libraries. Required mount failures
  must not become empty Docker-created directories; use explicit paths and
  `create_host_path: false` where applicable.
- Set access per application: playback-only media may be read-only, while native
  upload/import features require deliberate write access to the right roots.
  Never change shared ownership or permissions as incidental troubleshooting.
- Distinguish virtual disk capacity, partition size, filesystem size and mounted
  filesystem identity. Investigate discrepancies before proposing a resize.
- Measure RAM, swap activity and workload headroom; do not infer capacity from a
  quiet login page. Restore an integration or VPN only with valid credentials,
  and report dependent capabilities blocked while those are unavailable.
- Arcane handles ongoing runtime operations, not household identity. Rootful
  Docker access is host-root-equivalent. Verify supported project visibility and
  management without automatic adoption, configuration overwrite or database
  edits. Canonical Compose and Git remain distinct from application runtime data.
- Keep SSH/direct Compose recovery independent of Homarr, Arcane and Authelia.
  Preserve working services when an account-management task is deferred.

## Backup, restoration and cutover

Back up configuration, consistent application state and the required identity/
secret material as a coherent recovery set, with encryption and independent
recovery-key escrow. Git does not back up application data or excluded secrets.
Prove a restore into a separate empty location. A persistent mount or restart
policy alone does not prove recovery or reboot behavior.

Inspect backup metadata before deciding whether an encryption key is required;
do not display an emergency-kit key just because the file exists. Do not use
production media or credentials as disposable test fixtures. A live migration
needs explicit approval, a source-writer fence before the restored writer starts,
application-level verification and a rollback plan. Avoid two writable instances,
particularly for home automation with live devices. Do not reboot a live host as
an incidental qualification step.

## Clean host or existing host?

A clean supported host is useful as a reproducibility reference: it separates
product defaults from inherited state and can demonstrate documented installation
and recovery. It does not solve account setup, media authorization, backups or
migration by itself. A clean-host run is not qualification for a populated host.

Reusing an existing host is reasonable only after ownership and conflicts are
understood: project names, ports, networks/subnets, storage paths, secret custody,
resources and existing writers. Preserve unrelated workloads. Do not silently
adopt, prune or replace them. If those facts cannot be established or isolation
cannot be maintained, choose a new host and an explicit migration instead.

Keep both decisions separate: qualify the baseline on an empty supported VM/host
when approved, then decide whether to migrate the household. No automatic host
replacement or live cutover follows from this guidance. Existing-host support
beyond the accepted contract remains separately scoped work.

## Public repository hygiene

Commit reusable rules and fictional examples, not deployment exports. Keep real
names, usernames, email addresses, directory entries/UUIDs, domains, IP/subnet
maps, board IDs, private paths, credentials and access receipts in the private
operator deployment record. Do not copy chat, emergency kits, live `docker
inspect` output or API responses into the public repository. Secret scanning is
necessary but insufficient: manually review prose and filenames for personal and
infrastructure details. Pin release-specific implementation claims to tested
versions; do not freeze a transient plugin incompatibility into universal policy.

## Commissioning checklist

- [ ] Existing workloads and ownership inventoried; unrelated state preserved.
- [ ] Trusted client HTTPS, assets and container-side checks independently proven.
- [ ] Personal password setup complete; actual directory login proven.
- [ ] OIDC client compatibility and issuer reachability proven before cutover.
- [ ] Ordinary/admin board permissions and application access tested separately.
- [ ] Child content restrictions, defaults and revocation behavior tested.
- [ ] Existing accounts/history and local emergency administrator access retained.
- [ ] Arcane visibility, durable Compose and required restart behavior verified.
- [ ] Mount/access policy and capacity reviewed; blocked integrations explicit.
- [ ] Off-host recovery and a separate restore demonstrated, or marked incomplete.
- [ ] Further deployment or migration approved only after outstanding gates reviewed.
