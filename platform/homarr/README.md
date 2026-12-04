# Homarr household hub

This project runs Homarr v2.15.0 at `https://wildstone.home.arpa`. Caddy owns the normal HTTP/TLS surface and routes to the external `wildstone-routing` alias `household-hub:7575`; Homarr publishes no host port. `/appdata` is a fail-closed bind beneath `/srv/wildstone`.

## Identity and secret boundary

Homarr enables household OIDC only. The contract is issuer `https://auth.wildstone.home.arpa`, client `homarr`, confidential authorization code, `client_secret_basic`, PKCE S256, callback `https://wildstone.home.arpa/api/auth/callback/oidc`, scopes `openid profile email groups`, and claims `preferred_username`, `email`, and `groups`. Auth.js builds the callback from the production-shaped forwarded HTTPS origin. Homarr v2.15.0 uses its native generic `_FILE` entrypoint for the OIDC client secret, stable Auth.js `AUTH_SECRET`, and stable 64-hex `SECRET_ENCRYPTION_KEY`; values never enter Compose interpolation, argv, Git, or evidence.

Sign-out clears its local Homarr session before redirecting to the configured logout URL. Qualification must prove the Homarr session is gone and a new OIDC login works; it must not claim the upstream Authelia browser session was ended unless provider end-session behavior is separately configured and observed.

The active `identity` custody document remains one complete identity generation. It contains the provider digest and the Homarr-owned matching plaintext plus Homarr's stable auth and encryption secrets. Operators must not seal or project a partial Homarr-only identity document, because projection atomically replaces the whole `current` generation. Identity consumes only the digest; Homarr alone mounts the plaintext and Homarr secrets.

## Boards and Arcane authority

Homarr v2.15.0 supports board-level ACLs, not tile-level or section-level ACLs. Therefore the Arcane link must never be placed on the shared household board. Use the supported onboarding UI to create:

1. a private `household` board visible to ordinary household users; and
2. a separate private administrator board named `administration`, granted `View` only to the external `homarr-admins` group, containing one URL-only Arcane app tile.

`boards.fixture.json` is a reviewed onboarding contract, not an import payload. Current Homarr has no qualified stable board-seeding API, so operators apply and verify it through the supported onboarding UI; there is no direct database editing. Verify in separate clean browser sessions that an admin receives the administration board and Arcane URL while an ordinary user cannot list or render that board. Preserve user edits; do not reset or overwrite boards to reconcile drift.

The tile contains only `https://arcane.wildstone.home.arpa`. It uses the separate local Arcane login and does not grant root, SSH, Docker, Caddy, Arcane API, credential, token, or session authority. Household Owner and `homarr-admins` are Homarr permissions only.

## Host preparation and operation

These commands are a reviewed runbook; they do not authorize deployment.

```bash
sudo -i
cd /srv/wildstone
install -d -o root -g root -m 0700 /srv/wildstone/platform/homarr/appdata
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
```

After secret rotation, verify the complete generation, force-recreate Homarr, and repeat health plus OIDC login/logout. Do not print or attach logs; inspect only a bounded private terminal window if diagnosis requires it.

## Persistence, failure isolation, and recovery

Back up `/srv/wildstone/platform/homarr/appdata` only after stopping Homarr or using an application-consistent method. Encrypt the archive off-host and retain the matching reviewed local Git ciphertext and independent age-key escrow. Restore into an empty staging directory, verify ownership and database inventory, then make any writer cutover a separate approved action. Recreation and full Compose down/up with the same bind qualify container/daemon persistence; a physical host reboot remains a live-host qualification.

When Homarr unavailable, Caddy's explicit application routes, Arcane, SSH, and direct Compose remain independent. There is no application `depends_on` edge to Homarr and no wildcard Caddy fallback through Homarr. Recovery works by SSH and direct Compose:

```bash
sudo -i
cd /srv/wildstone
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml ps
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml stop homarr
# Inspect or recover other projects with their own direct Compose files; do not invoke Homarr.
docker compose --env-file /srv/wildstone/config/platform/homarr/compose.env -f platform/homarr/compose.yaml up -d --wait --wait-timeout 180
```

Rollback changes only the reviewed definition/ciphertext generation and recreates the service. It preserves `/appdata`; never silently delete or reinitialize state.
