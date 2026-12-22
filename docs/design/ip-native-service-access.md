# IP-native foundation access — source contract and development evidence

Status: source/fixture implementation; real-app hosted experiment is prepared,
**not yet run**. This is not release qualification or proof of an owner's browser.
The source branch does not authorize operational changes to an existing VM.

## Reviewed upstream authority (exact pinned tags)

- Homarr **v2.15.0**, commit `ae07400d304f5ed2f36763cfbc6b1d3f5565f957`:
  - [`Dockerfile`](https://github.com/homarr-labs/homarr/blob/ae07400d304f5ed2f36763cfbc6b1d3f5565f957/Dockerfile)
    sets `AUTH_PROVIDERS=credentials` by default.
  - `packages/auth/env.ts`, `providers/filter-providers.ts` and
    `providers/credentials/credentials-provider.ts` explicitly support the
    `credentials` provider; this is not LDAP or OIDC impersonation.
  - `packages/auth/configuration.ts` constructs credentials sessions in the DB
    and sets a host-only `homarr.session-token` cookie (`HttpOnly`, `SameSite=Lax`,
    `Secure` when the forwarded protocol is HTTPS). CSRF/callback cookies use
    Homarr-specific prefixes; cookies are host-scoped, **not port-scoped**.
  - `apps/nextjs/src/app/api/auth/[...nextauth]/route.ts` derives secure-cookie
    behavior from `x-forwarded-proto`/`x-forwarded-host`. `packages/auth/redirect.ts`
    derives absolute callback origins from these same headers. Keep trusted
    Caddy forwarding and HTTPS; do not disable secure cookies or trust arbitrary
    host headers. The canonical IP route constrains Host; `AUTH_URL=https://<IP>`
    matches it. `AUTH_TRUST_HOST` remains unchanged, not an authentication bypass.
  - `apps/nextjs/src/proxy.ts` redirects unfinished onboarding to `/init`.
    `e2e/shared/actions/onboarding-actions.ts` and `e2e/onboarding.spec.ts`
    exercise native **Welcome home. → Get started → Create your administrator →
    Start with familiar defaults → Review (6/6) → Build my board**.
  - **Existing-state caution:** `apps/tasks/src/on-start/session-cleanup.ts`
    deletes sessions belonging to providers removed from `AUTH_PROVIDERS`.
    Switching `oidc` to `credentials` is not a zero-write operation or an account
    migration. Existing OIDC users are not magically converted to local users;
    a completed wizard does not reopen just because the provider changes.
    This installer refuses conflicting prepared state rather than modifying it.
- Arcane **v3.2.1**, commit `e48ad82dc0ff0531e909bf86006a251b4112b416`:
  - `backend/internal/config/config.go` declares **`ARCANE_APP_URL`** and local
    authentication settings. `GetAppURL()` returns this value when provided.
  - `backend/internal/middleware/cors.go` derives allowed origins as
    `u.Scheme + "://" + u.Host`, retaining a port and permitting a numeric IP.
    `csrf.go` feeds the same origins to Go CrossOriginProtection. No origin
    bypass is necessary for `https://<IP>:8443`.
  - `backend/pkg/httpx/request.go` validates WebSocket origin hosts against
    the request host or configured app URL (including the port).
  - `backend/pkg/cookie/cookie_util.go` uses secure `__Host-token` access-session
    cookies and `__Secure-refresh` refresh cookies. Keep trusted proxies narrow
    and forwarded HTTPS intact. Homarr's cookie namespace does not collide.
  - `backend/internal/user/service.go` `EnsureDefaultAdmin` creates Arcane's
    native initial technical administrator only on empty state and writes its
    random bootstrap password to private `initial-admin-password`. There is no
    proven browser-only first-owner enrollment replacing that bootstrap login.
    Disabling the default admin without another account does not create a wizard.
    The existing private installer-console reveal remains necessary; SSH is not.
  - `tests/utils/auth.util.ts` exercises `/login`, **Sign in to Arcane**, dashboard,
    forced **Change Default Password**, and authenticated `/api/auth/me`.

## Selected canonical policy

Basic `Settings.access_profile` is **`ip-native`**:

| Endpoint | Purpose | Authentication / trust |
|---|---|---|
| `http://<private-IP>/` TCP80 | launchpad with actual links | read-only, no credentials |
| `http://<private-IP>/wildstone-local-root.crt` | public CA only | compare X.509 SHA-256 independently before import |
| `https://<private-IP>/` TCP443 | Homarr | native credentials/setup; verified client CA trust |
| `https://<private-IP>:8443/` TCP8443 | Arcane | independent native administrator; verified client CA trust |

Separate root origins avoid unproven path-prefix rewriting; both pinned UIs use
absolute API/login/assets paths. These are not direct published app ports.
Only Caddy publishes on the confirmed private address; Docker and LDAP boundaries
are unchanged. The exact port set is present in generated `.env`, Compose,
preflight policy, approval disclosure, test fixtures and plan. All existing image
pins, custody secrets and semantic receipts are preserved. Personal users are
created manually in the native UI, never by production installation.

`commissioned-oidc` explicitly retains the parked hostname/OIDC commissioning
contract. It is not the basic default or an automatic update route. Native
provider/origin choices are an allowlisted source-owned settings profile, not
browser-supplied arbitrary environment values. Profile/config drift is refused.

## Caddy numeric-origin transport policy

Pinned Caddy 2.11.9 source `modules/caddyhttp/server.go` enforcementHandler rejects
an empty TLS ServerName against any nonempty Host when global `strict_sni_host on`
is used. Normal numeric-URL clients correctly omit SNI; adding only an IP SAN or
`default_sni` cannot fix HTTP421. Native rendering therefore uses `default_sni <IP>`
for certificate selection and **per-origin enforcement**, not unconditional
`strict_sni_host insecure_off`: hostname routes reject every nonmatching SNI
(including empty) with 421; IP routes allow only empty SNI or that exact IP and
reject other explicit SNI with 421. Host route matching remains exact; unknown
HTTPS hosts get 404. Application CSRF/origin and secure-cookie protections remain
unchanged. The commissioned renderer retains its original global strict policy.

The HTTP launchpad is an explicit `http://<IP>` site plus a generic default-deny
site. A generic HTTP site's inner Host matcher alone loses precedence to Caddy's
automatic HTTPS redirect once an HTTPS IP site exists. The hosted experiment uses
the real canonical 80/443/8443 mapping and checks that the launcher stays HTTP 200.

Local real-Caddy regression (`bootstrap.tests.real_ip_ingress`) passed: trusted
numeric/no-SNI TLS1.3 on both app listeners reached routing (502 deliberately,
**no backend apps in this local test**); cross-host/no-SNI and mismatched explicit
SNI returned 421; unknown HTTPS hosts 404; 24 unknown-Host/path/method HTTP refusals;
exact launch links/public-cert allowlist and owned-process cleanup. Listeners,
storage, admin and certificate root are rebased to owned loopback scratch; this
is not real-app/browser or unchanged automatic-redirect qualification.

## TLS contract

A LAN IP does not make a private CA publicly/browser trusted. The launchpad may
be opened without trust; native sign-in requires importing the **independently
verified** public CA on each intended client. Installation prints the DER X.509
SHA-256 fingerprint in the trusted terminal. HTTP cannot authenticate its own CA
download. Do not use `-k`, browser certificate-error switches, plaintext login or
secure-cookie disabling as qualification evidence. The hosted experiment first
requires an untrusted Chromium refusal, then imports the public CA into an owned
NSS trust store and repeats without validation bypass. Whether a specific owner
client trusts the CA is a separate pending gate.

## Exact development experiment dispatch (parent-owned)

Dispatch the already registered `architecture.yml` workflow on the reviewed branch
with `ip_service_access_experiment=true` and
`expected_source_commit=<full exact 40-character dispatched commit>`.
Leave `development_experiment=false` and `verify_owned_recreation=false`.
Its independent `ip-native-development` job calls
`.github/workflows/ip-service-access.yml` / `ip-native-experiment` with explicit
`confirm_disposable_runner=true`. This wrapper avoids requiring a new standalone
manual workflow to exist on the default branch before the first branch trial.
All existing required jobs remain unchanged; the experiment has no dependency
on their completion. A direct standalone dispatch is also defined once registered.

Before browser preparation or fixture startup, the hosted job downloads reviewed
Compose **v2.40.3**, checks SHA-256
`dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372`, installs
that identical blob into `/usr/local/lib/docker/cli-plugins/docker-compose` and
`/usr/libexec/docker/cli-plugins/docker-compose`, compares both installed files,
and checks both direct versions. It also requires
`env -u DOCKER_CONFIG HOME=/nonexistent docker compose version --short` to report
`2.40.3` and invokes the actual `foundation.Runtime().run` version command as
root with production `SAFE_ENV`. A home-only plugin installation is insufficient:
production runtime deliberately uses `HOME=/nonexistent` and discards
`DOCKER_CONFIG`. These installation/version commands run only on the authorized
disposable hosted runner; local safety tests fake the subprocess boundary.

It refuses non-GitHub-hosted execution before mutation. On its disposable runner,
it requires no existing containers/canonical `/srv/wildstone`/routing network,
uses source discovery for an actual RFC1918 address, reserves TCP80/443/8443,
builds and extracts the exact commit's development archive, and imports production
code **from that extraction**, not checkout. It prepares explicit disposable
fixture storage/secrets (not a full custody installation), starts the three real
pinned apps via canonical generated Compose, exercises both launch links and
native credentials in Chromium, verifies secure cookies and persistent sessions,
and reads back container/network cleanup. The root-equivalent Arcane socket is
confined to this hosted runner. No operator VM or shared host daemon is a target.

Only allowlisted booleans, closed stages and public digests are exported, alongside
the public development archive/checksum. No app logs, HAR, traces, screenshots,
cookies, user passwords or secret files leave private runner scratch. The fixture
filesystem is disposed with the hosted runner, not offered as reusable installation.
Existing required workflows/gates are unchanged. Experiment success is not full
installer, cold-boot, release, independent review or owner-client qualification.

## Pending gates

1. Parent review/push and exact-head hosted experiment; fix real integration
   failures if any, without substituting mocks or broadening trust.
2. Independent spec and quality review, full applicable required CI, exact artifact
   acceptance and separately authorized fresh-VM installer/cold-boot qualification.
3. Owner-client CA import and actual LAN native login/setup proof.

No working VM has been touched by this source worker. No updater, reset, state
adoption, migration, account conversion or automatic repair is implemented.
