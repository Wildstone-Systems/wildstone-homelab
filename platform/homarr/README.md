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
