# Homarr household hub

This project runs Homarr v2.15.0 at `https://wildstone.home.arpa`. Caddy owns the normal HTTP/TLS surface and routes to the external `wildstone-routing` alias `household-hub:7575`; Homarr publishes no host port. `/appdata` is a fail-closed bind beneath `/srv/wildstone`.

## Identity and secret boundary

Homarr enables household OIDC only. The contract is issuer `https://auth.wildstone.home.arpa`, client `homarr`, confidential authorization code, `client_secret_basic`, PKCE S256, callback `https://wildstone.home.arpa/api/auth/callback/oidc`, scopes `openid profile email groups`, and claims `preferred_username`, `email`, and `groups`. Auth.js builds the callback from the production-shaped forwarded HTTPS origin. Homarr v2.15.0 uses its native generic `_FILE` entrypoint for the OIDC client secret, stable Auth.js `AUTH_SECRET`, and stable 64-hex `SECRET_ENCRYPTION_KEY`; values never enter Compose interpolation, argv, Git, or evidence.

Auth.js runs on Node.js and reaches that issuer over Caddy's internal-CA HTTPS route. Homarr consumes Caddy's landed public export at `/srv/wildstone/config/platform/caddy/wildstone-local-root.crt`, mounts that public certificate only read-only at `/run/wildstone/trust/caddy-local-root.crt`, and never mounts Caddy's private data tree. `NODE_EXTRA_CA_CERTS` covers ordinary Node TLS, while Homarr v2.15.0's Auth.js custom dispatcher explicitly supplies its own CA list and therefore also requires the supported `LOCAL_CERTIFICATE_PATH=/run/wildstone/trust` directory. It never mounts Caddy's private `root.key` and never disables TLS verification. The bind uses `create_host_path: false`, so a missing public root fails closed at container creation rather than creating an empty substitute.

Homarr local sign-out clears its local Homarr session. Qualification proves that protected access is lost and that a subsequent OIDC login creates a fresh Homarr session. The provider browser session remains active in the qualified Auth.js flow; this is not an Authelia global logout, and the runbook must not claim provider-session termination unless an end-session integration is separately configured and observed.

The active `identity` custody document remains one complete identity generation. It contains the provider digest and the Homarr-owned matching plaintext plus Homarr's stable auth and encryption secrets. Operators must not seal or project a partial Homarr-only identity document, because projection atomically replaces the whole `current` generation. Identity consumes only the digest; Homarr alone mounts the plaintext and Homarr secrets.

## Boards and Arcane authority

Homarr v2.15.0 supports board-level ACLs, not tile-level or section-level ACLs. Therefore the Arcane link must never be placed on the shared household board. On a new instance, use the supported onboarding UI to create:

1. a private `household` board granted `View` to the built-in `everyone` group, with URL-only `Jellyfin`, `Photos`, and `Recipes` app items from `boards.fixture.json`; and
2. a separate private administrator board named `administration`, granted `View` only to the external `wildstone_owners` group created by the identity first-owner contract, containing one URL-only Arcane app tile.

`boards.fixture.json` is a reviewed onboarding contract, not an import payload. Current Homarr has no qualified stable external board-seeding interface. Operators apply it through the supported onboarding UI; there is no direct database editing. Before creating anything, list existing boards, apps, groups, and ACLs. Create only absent objects, compare matching objects to the fixture, and stop for review on conflicts; reruns must preserve user edits rather than reset or overwrite boards.

The real qualification automates the same current-image onboarding and tRPC path against a blank isolated `/appdata`. It uses separate real browser sessions to prove that an administrator can list and render `administration` and its Arcane URL while an ordinary user can list only `household` and cannot open or render the administrator board. This automation is qualification evidence, not a production reconciler or unsupported import path.

The tile contains only `https://arcane.wildstone.home.arpa`. It uses the separate local Arcane login and does not grant root, SSH, Docker, Caddy, Arcane API, credential, token, or session authority. Household Owner and `wildstone_owners` are Homarr permissions only.

## Bounded CLI-foundation onboarding adapter

`onboarding.py` promotes only the pinned v2.15.0 supported onboarding claim and
UI tRPC flow into a callable adapter; it does not import the smoke or edit a
database. This is a **foundation-only profile**, not `boards.fixture.json`
seeding: `household` is private and empty with `everyone: view`; the separate
private `administration` board has `wildstone_owners: view` and URL-only Arcane
and Authelia links. There are no catalog tiles or LLDAP proxy/tile. Arcane still
requires its independent local administrator login. The installer must attest
that exactly the Homarr, Authelia and Arcane HTTPS routes in `onboarding.ROUTES`
are installed and reviewed before calling this profile.

Library seam (not a new CLI or browser driver): construct
`Onboarding(fetch, private_receipt_path, first_owner_username)` and call
`apply(approved=True, installed_routes=ROUTES, authenticate=owner_oidc_login)`.
The fixed plan above must be shown and approved by the caller; omitted/false
approval performs no HTTP or filesystem operations. `fetch` accepts same-origin
relative `path`, keyword `method` and JSON `value`, and returns a dictionary with
HTTP `status` and string `body`. It must use a private, trusted-TLS, same-origin
browser/session transport with bounded network reads and request deadlines,
preserve the claim cookie and OIDC session in memory,
reject redirects to another origin for API requests, and never log headers,
cookies, bodies or raw exceptions. `authenticate()` completes real first-owner
OIDC in that **same session**, after external-group creation; it is not a trusted
boolean proof. The adapter reads `/api/auth/session`, the external admin-group
permissions and synchronized first-owner membership itself before setup/grants.
Credential/token entry belongs only in that private session, protected files or
TTY, never argv, environment or output. There is no credential-bearing command.

Use an existing caller-owned mode-`0700` receipt directory. The adapter creates a
mode-`0600`, exclusive, fsynced `pending` receipt **before the first remote write**
and atomically publishes `complete` only after exact board/app/ACL read-back.
The receipt contains only state and a digest, not raw API documents or secrets.
Concurrent creation, pending/corrupt evidence, unknown HTTP outcomes, changed
board settings/items/links/ACLs, unexpected inherited global access, nonfresh
onboarding or conflicting foundation board/link names stop with `RecoveryRequired`.
The pinned upstream seeded `dashboard` and starter apps are preserved. The fresh
flow creates a new private `household` board first and supplies its exact returned
`board.id` to `completeSetup`; omitting that ID can silently select the sole old
board. Setup changes server appearance/culture/analytics and server/everyone home
board defaults to the new household board. It never adopts, renames or changes
old board content, layout or ACLs. Existing unrelated apps are retained; only the
two newly added links are checked against the foundation link profile.
**Pinned-version compatibility limit:** completed reruns stop with
`RecoveryRequired` before any HTTP, login callback or receipt write, even when
state is unchanged. They do not return `complete` from an old digest. Homarr
v2.15.0 has no qualified nonmutating full-layout readback/precheck seam (details
below), so safe automatic completed-state verification is unavailable. Fresh
approved onboarding still publishes `complete` only after exact readback.
No reset, adoption, overwrite, credential rotation, rollback or automatic POST
retry is provided. After an
interruption, retain the receipt and inspect the actual supported UI/API state
privately; reconcile uncertain effects under a **separate operator-reviewed
recovery action**. Never delete pending evidence merely to rerun onboarding.

The API observations are the existing `tests/real_homarr_smoke.py` plus pinned
upstream `packages/api/src/router/{board.ts,group.ts,onboard/onboard-router.ts}`
and `apps/nextjs/src/app/api/onboarding/claim/route.ts` at v2.15.0. In particular,
queries use GET with superjson input; mutations use POST. **GET does not imply
read-only:** pinned [`board.ts`](https://github.com/homarr-labs/homarr/blob/v2.15.0/packages/api/src/router/board.ts)
`getBoardByName` and `getHomeBoard` call `getFullBoardWithWhereAsync` with repair
enabled (lines 1187–1223, 3034–3103). Missing/duplicate Mobile or Base roles,
nonzero Mobile breakpoint, or duplicate breakpoints trigger
`seedProtectedBoardLayoutsAsync` (3155–3165) before returning. The repair flag is
internal, not a public input. `getManageOverview` selects only one layout
(409–423), so cannot rule out those conditions; `getBoardSettings`,
`getAllBoards`, `catalog` and `getItems` do not return the full layout set.
Server-rendered board reads delegate to the same repairing query.
`/api/backup/export` is not a substitute: it creates a temporary SQLite backup,
performs checkpoint/VACUUM operations and exports the database and encryption
key. No database access or broader backup observer is introduced here.
Fresh-flow `_snapshot` now uses only nonrepairing `getAllBoards`, bounded
`getItems` and `getBoardPermissions`. This verifies new board identity, visibility,
creator, items and all ACL grants without invoking a repairing board read. It
still cannot prove every full-layout invariant for safe completed-state reruns.
ACL verification uses `board.getBoardPermissions` (all explicit users/groups
and inherited grants), not the membership-filtered ACL subset from
`board.getBoardByName`.

Run simulated coverage with
`python3 -m unittest discover -s platform/homarr/tests -p test_onboarding.py -v`.
These fake-HTTP tests establish adapter intent/read-back, **not actual ordinary
user denial, browser rendering, or Authelia SSO**. An approved isolated-VM manual
additive continuation has exercised real Owner OIDC, explicit-new-ID setup,
nonrepairing readback and exact ACLs while preserving the seeded dashboard and
four starter apps. It retained the original pending receipt unchanged, with
separate private continuation evidence; that is not an automated fresh-CLI or
resumable-recovery qualification. No existing ordinary probe account was
available, so ordinary-user login denial, browser rendering and complete
clean-VM/reboot qualification remain release gates.

## Private CLI session transport (source-qualified, fake-tested)

`session.py` supplies `Session(public_root_path, rfc1918_ingress, owner)`;
pass its bound `fetch` and `authenticate` methods to the existing `Onboarding`.
Keep it in a `with Session(...) as session:` block around the approved operation.
The caller still owns plan approval, installed-route attestation and receipt
handling. This slice does not wire the CLI or change completed-receipt refusal.
The canonical home origin remains `https://wildstone.home.arpa` (not a new
`home.` alias); the other foundation origins are `auth.` and `arcane.` beneath
that hostname. API fetches are home-only and reject every redirect. OIDC
navigation is limited to home/auth, never Arcane or an external origin. Bounded
GET navigation accepts 302/303/307/308; no POST body is redirected. Non-Secure
`homarr.color-scheme` and `homarr.locale` preference cookies from the home origin
are discarded, never sent. Authentication cookies and all other cookies still
require Secure, and TLS/origin restrictions are unchanged.

Connections go directly to the explicit RFC1918 IPv4 ingress on port 443 while
retaining canonical Host, TLS SNI and hostname verification against the supplied
Caddy **public** root. No proxy environment, insecure TLS option, DNS override,
CA private key, browser dependency or provider implementation is used. Separate
in-memory origin cookie jars retain the claim, CSRF, PKCE and session cookies
without exposing Authelia's parent-domain cookie to Homarr. Cookies are not
persisted; close/exceptions clear cookie state. Requests/responses are capped at
2 MiB, cookie state at 64 entries/64 KiB (8 KiB each), each wire request at 30
seconds with at most 15 seconds per I/O, and navigation at 12 requests per chain.
No credential-bearing POST is retried or redirected. TLS key logging from
`SSLKEYLOGFILE` is not enabled.

`authenticate()` follows the pinned server/client flow: Homarr CSRF GET and
form-encoded OIDC sign-in POST; Authelia authorization redirect carrying
`flow=openid_connect&flow_id=<server UUID>`; JSON first-factor POST; explicit
consent GET/POST for only `homarr`, `openid profile email groups` and the approved
identity claims, without saved preconfiguration; then the original authorization
URL and Homarr callback/session readback. The actual servers own PKCE, state,
code/token/signature validation and user/group synchronization. The pinned
provider does not enable a nonce check; no nonce validation is claimed. This
transport never generates/exchanges/verifies OIDC tokens itself. Onboarding
independently checks Owner identity, permissions and group membership afterward.

Password input defaults to non-echoing controlling `/dev/tty` only; missing TTY
or getpass echo fallback refuses. Tests may supply a one-shot ephemeral
`password_callback`; no password argument, environment variable, disk file or
logging interface exists. The callback is released after use. Python memory is
not a forensic zeroization boundary. Authentication is single-attempt; errors
are static/redacted and uncertain remote effects require receipt recovery.
Only the current fresh-session **one-factor, explicit-consent** foundation
profile is supported. A 2FA response (`status: OK` without a redirect/data),
reauthentication, changed consent, passkey/device flow or unexpected portal state
fails closed, never succeeds on a boolean callback or cookie presence. A human
browser cannot continue this private in-memory jar merely by opening a printed
URL. Supporting those interactions needs a separately reviewed same-session
handoff or bounded second-factor protocol, not cookie export or disabling CSRF.

Source inspection: Homarr v2.15.0 resolves to
[`ae07400d304f5ed2f36763cfbc6b1d3f5565f957`](https://github.com/homarr-labs/homarr/tree/ae07400d304f5ed2f36763cfbc6b1d3f5565f957):
`packages/auth/{configuration.ts,session.ts,providers/oidc/oidc-provider.ts}`,
`packages/api/src/onboarding-claim.ts` and the claim route. Its `bun.lock` pins
NextAuth `5.0.0-beta.32` / `@auth/core` `0.41.3`; inspected core
`lib/{index.js,actions/signin/authorization-url.js,actions/callback/oauth/callback.js,utils/cookie.js}`.
Homarr overrides default Auth.js cookie names (`__Host-homarr.csrf-token`,
`__Secure-homarr.pkce.cooldown`, `homarr.session-token`); production code does not
hardcode cookie names. Authelia v4.39.28 resolves to
[`8da42b2348b0351c6284a2940a9c5eec3d4cd3fd`](https://github.com/authelia/authelia/tree/8da42b2348b0351c6284a2940a9c5eec3d4cd3fd):
`internal/server/handlers.go`, `internal/handlers/{handler_firstfactor_password.go,response.go,handler_oauth2_authorization_consent_core.go,handler_oauth2_consent.go}`,
`internal/oidc/{client.go,types.go}`, and UI services `Password.ts` /
`ConsentOpenIDConnect.ts` plus `DecisionFormView.tsx` establish the exact DTOs,
flow redirects and consent selection. The isolated-VM continuation described
above subsequently verified this production Session's real Owner SSO and the
production nonrepairing board/ACL readback helpers.

Run `python3 -m unittest discover -s platform/homarr/tests -p test_session.py -v`.
These fixtures remain fake-only; they are not themselves TLS or SSO evidence.
Ordinary-user login denial, nonrepairing full-layout verification and complete
fresh-CLI/reboot qualification remain explicit later gates.

## Host preparation and operation

These commands are a reviewed runbook; they do not authorize deployment.

```bash
sudo -i
cd /srv/wildstone
install -d -o root -g root -m 0700 /srv/wildstone/platform/homarr/appdata
test -s /srv/wildstone/config/platform/caddy/wildstone-local-root.crt
openssl x509 -in /srv/wildstone/config/platform/caddy/wildstone-local-root.crt -noout >/dev/null
docker network inspect wildstone-routing >/dev/null 2>&1 || docker network create wildstone-routing
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml config
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml pull
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml up -d --wait --wait-timeout 180
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml ps
python3 platform/caddy/routes.py validate --routes platform/homarr/routes.fixture.json
python3 platform/caddy/routes.py check-aliases --routes platform/homarr/routes.fixture.json --network wildstone-routing
```

The private `compose.env` contains only paths:

```dotenv
HOMARR_APPDATA_PATH=/srv/wildstone/platform/homarr/appdata
WILDSTONE_ROUTING_NETWORK=wildstone-routing
HOMARR_OIDC_CLIENT_SECRET_FILE=/run/wildstone/secrets/current/identity/homarr-oidc-client-secret
HOMARR_AUTH_SECRET_FILE=/run/wildstone/secrets/current/identity/homarr-auth-secret
HOMARR_ENCRYPTION_KEY_FILE=/run/wildstone/secrets/current/identity/homarr-encryption-key
CADDY_PUBLIC_ROOT_CA_FILE=/srv/wildstone/config/platform/caddy/wildstone-local-root.crt
```

After secret rotation, verify the complete generation, force-recreate Homarr, and repeat health plus OIDC login/logout. Do not print or attach logs; inspect only a bounded private terminal window if diagnosis requires it.

After Caddy CA rotation, first verify the new public certificate at the same custody path. The real v2.15.0 qualification proves that the same running Homarr process fails closed while CA1 remains mounted, then that its Auth.js custom dispatcher dynamically reloads the replaced public certificate and completes a fresh CA2 OIDC flow. This differs from ordinary Node trust: `NODE_EXTRA_CA_CERTS` is process-startup configuration. Therefore the production runbook still force-recreates Homarr after landing CA2, then repeats discovery, OIDC login/logout, and health qualification; the qualification also proves that post-recreation CA2 flow. If the CA file is absent, malformed, stale, or does not sign the issuer certificate, stop: Homarr must remain unavailable or OIDC must fail closed. Never copy or mount the CA private key to recover trust.

## Persistence, failure isolation, and recovery

Back up `/srv/wildstone/platform/homarr/appdata` only after stopping Homarr or using an application-consistent method. Encrypt the archive off-host and retain the matching reviewed local Git ciphertext and independent age-key escrow. Restore into an empty staging directory, verify ownership and database inventory, then make any writer cutover a separate approved action. Recreation and full Compose down/up with the same bind qualify container/daemon persistence; a physical host reboot remains a live-host qualification.

When Homarr unavailable, Caddy's explicit application routes, Arcane, SSH, and direct Compose remain independent. There is no application `depends_on` edge to Homarr and no wildcard Caddy fallback through Homarr. The isolated qualification stops Homarr, then proves a separate application through real Caddy TLS routing, a separately authenticated Arcane-equivalent recovery route, a host-namespace SSH-protocol banner listener, and direct `docker compose ps` plus force-recreation of the independent services. This establishes process and network separation without claiming a live host SSH login. Recovery works by SSH and direct Compose:

```bash
sudo -i
cd /srv/wildstone
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml ps
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml stop homarr
# Inspect or recover other projects with their own direct Compose files; do not invoke Homarr.
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml up -d --wait --wait-timeout 180
```

Rollback changes only the reviewed definition/ciphertext generation and recreates the service. It preserves `/appdata`; never silently delete or reinitialize state.
