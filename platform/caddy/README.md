# Caddy private routing foundation

This project implements issue #369's private-LAN-first ingress contract. Caddy
is the only default publisher of application HTTP ports. Every hostname has one
explicit upstream; there is no wildcard route and no household-service
fallback. Unknown HTTP hosts receive 404, unknown TLS names fail the handshake,
and an unavailable declared upstream receives 502 without falling through to a
different application.

The supported first profile is Ubuntu Server 24.04 on x86-64, Docker Engine,
and Docker Compose. Caddy uses its internal CA for `home.arpa` and for the
private owned-domain mode in this slice. Public ACME and provider-specific DNS
plugins are intentionally outside this contract.

## Files and authority

- `compose.yaml` is the production-shaped, digest-pinned Caddy project.
- `routes.py` strictly validates a versioned JSON route manifest and renders a
  deterministic Caddyfile.
- `routes.lan.fixture.json` and `routes.owned-domain.fixture.json` contain only
  scrubbed names.
- Local Git records the route manifest and Compose intent. The generated
  Caddyfile is deployed only after validation.
- `/srv/wildstone/platform/caddy/data` persists certificates and CA material.
- `/srv/wildstone/platform/caddy/config` persists Caddy runtime state.
- `/srv/wildstone/config/platform/caddy` is the default generated configuration
  directory; `Caddyfile` and `routes.json` live beneath it.

The Caddy process runs as the explicitly configured `CADDY_UID:CADDY_GID`.
Create the state directories with that ownership and mode `0700`; create the
configuration directory and Caddyfile as readable by that identity. Compose
mounts the whole configuration directory at `/etc/caddy` as a read-only directory bind,
so the atomic inode replacement performed by the renderer is visible to the
running container. The Caddy data tree contains CA private
material and belongs in an encrypted off-host backup. Do not distribute
`root.key` to clients. Loss of the data tree rotates the CA and requires every
client to remove the old trust anchor and enroll the new one.

The reviewed public-root custody interface for application clients is the
mode-`0644` export `/srv/wildstone/config/platform/caddy/wildstone-local-root.crt`.
It is published from Caddy's private `/data/caddy/pki/authorities/local/root.crt`
by the procedure below. Homarr mounts that one public certificate read-only and
supplies it to Node/Auth.js; it must never mount `root.key` or the Caddy data directory.
After CA replacement, validate the public certificate and recreate Homarr so
Node loads the new anchor at process startup. A missing or stale root must fail
closed rather than disabling certificate verification.

## IP-first foundation landing

The foundation calls this same renderer with its validated RFC1918 ingress.
`http://<ingress>/` then serves a self-contained, read-only Wildstone orientation
page with GET/HEAD, no hostname redirect and no DNS/client trust requirement.
Only that numeric host and Caddy's **normalized root path** match GET/HEAD.
Normal root aliases such as `//`, `/./`, `/a/../`, `/%2e/` and `/%2f` return
the same static page; this is not a literal raw-URI restriction. Arbitrary
non-root paths (for example `/admin`, `/foo` and `/foo/bar`), other hosts and
other methods retain 404. Normalization grants no filesystem or application
access. HTTPS application and loopback health routes are unchanged. No extra port,
container, file server, credentials, application login or setup API is added.
The HTML is embedded in `routes.py`; its sole variable is the strictly validated
canonical IPv4 address, never request headers or filesystem contents.

The generic renderer remains default-deny without an explicit `--ingress`.
For a standalone reviewed configuration, `render --ingress 192.168.50.10 ...`
enables the same page; use the exact private address configured for Compose.
Do not run standalone render over a foundation-managed installation: foundation
owns its exact configuration/custody verification, and older prepared bytes must
refuse rather than be rewritten. Trial the changed foundation on a separate
fresh VM, leaving the existing working VM intact (see `bootstrap/OPERATOR.md`).

An isolated non-Docker acceptance driver is available:

```sh
python3 -B bootstrap/tests/real_ip_landing.py \
  --caddy /path/to/reviewed-user-owned-caddy \
  --evidence /path/to/new-scratch-directory --browser
```

It adapts the real canonical Caddyfile, preserves the routes and changes only
listeners, automatic redirects, HTTP protocols (no test UDP listener), admin and storage to an owned loopback profile.
It demonstrates old IP 404 versus new GET/HEAD 200, hostile/unknown authority and
path/method refusal, unchanged TLS/health config and desktop/mobile rendering.
The optional browser uses Playwright/Chromium's explicit test-only HTTP transport
to that Caddy listener; it does not edit DNS/routes/hosts files or proxy native
applications. It does not qualify the real LAN socket, browser-to-VM access,
native app onboarding, full installation or reboot. All owned processes stop.

## Route manifest

The exact schema is:

```json
{
  "schema_version": 1,
  "certificate_mode": "internal",
  "routes": [
    {
      "name": "household",
      "host": "wildstone.home.arpa",
      "upstream": "household-hub:7575"
    }
  ]
}
```

Names and hosts are canonical lowercase DNS names. Upstreams are Docker DNS
aliases plus an explicit container port; URLs, IP addresses, credentials,
wildcards, paths, implicit ports, duplicate names, duplicate hosts, unknown
fields, duplicate JSON keys, and unsupported certificate modes fail closed.

Validate and render before changing the running service. The deployment env file
is authoritative for the bind and configuration directory; for example:

```dotenv
WILDSTONE_INGRESS_BIND_ADDRESS=192.168.50.10
CADDY_CONFIG_DIR=/srv/wildstone/config/platform/caddy
```

Do not set `WILDSTONE_TEST_ONLY_ALLOW_LOOPBACK` in a normal deployment. It exists
only so the tracked fixture and isolated real smoke can bind `127.0.0.1`.

```bash
python3 platform/caddy/routes.py validate \
  --routes /srv/wildstone/config/platform/caddy/routes.json
python3 platform/caddy/routes.py render \
  --routes /srv/wildstone/config/platform/caddy/routes.json \
  --output /srv/wildstone/config/platform/caddy/Caddyfile

docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml config

docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml run --rm ingress-preflight

docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml run --rm --no-deps caddy \
  validate --config /etc/caddy/Caddyfile --adapter caddyfile
```

The `ingress-preflight` command above validates the actual `WILDSTONE_INGRESS_BIND_ADDRESS`
rendered by Compose, rather than a separately hard-coded example. It accepts only canonical RFC 1918 IPv4 addresses in normal
deployments and fails closed before Caddy can start or publish ports. Caddy's
normal `depends_on` path requires the same digest-pinned preflight to complete
successfully.

The renderer atomically replaces an existing Caddyfile only after the complete
manifest passes. A validation or write failure leaves the previous file in
place.

## Private routing network

Create the shared bridge once, then attach only routed services:

```bash
docker network inspect wildstone-routing >/dev/null 2>&1 || \
  docker network create wildstone-routing
```

An application project joins that external network with one unique alias and
uses `expose` only when useful for documentation. Applications must not publish host ports in the normal profile:

```yaml
services:
  household:
    expose: ["7575"]
    networks:
      routing:
        aliases: ["household-hub"]
networks:
  routing:
    name: wildstone-routing
    external: true
```

Caddy alone publishes TCP 80 and 443. `WILDSTONE_INGRESS_BIND_ADDRESS` is
required and must be the confirmed private ingress address; it never defaults
to `0.0.0.0`. UDP 443/HTTP3 is not part of the first profile. Ports 2019 and
8080 are loopback-only inside the container and are never host-published.

Start and inspect the project:

```bash
python3 platform/caddy/routes.py check-aliases \
  --routes /srv/wildstone/config/platform/caddy/routes.json \
  --network wildstone-routing
docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml up -d
docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml ps
```

For a validated zero-downtime configuration update:

```bash
python3 platform/caddy/routes.py check-aliases \
  --routes /srv/wildstone/config/platform/caddy/routes.json \
  --network wildstone-routing
docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml exec caddy \
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml exec caddy \
  caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
```

## LAN DNS installation

`home.arpa` is reserved for residential networks, but reservation does not
create DNS records. The explicitly supported resolver adapter in this profile is
dnsmasq. The generator emits exact A records: one `host-record` per manifest host;
it emits no wildcard, suffix rule, or AAAA record. Substitute the host's confirmed
RFC 1918 ingress address and the household resolver's address below.

The installer already renders the manifest-derived fragment at
`/srv/wildstone/config/platform/caddy/dnsmasq.conf`; this file is a handoff and
does not prove that any client uses it. To regenerate an operator-staged copy,
generate the fragment atomically, back up the prior installed fragment (if any),
install the generated file, test the complete dnsmasq configuration, and only
then restart dnsmasq so it rereads the configuration fragment:

```bash
python3 platform/caddy/routes.py render-dnsmasq \
  --routes /srv/wildstone/config/platform/caddy/routes.json \
  --address 192.168.50.10 \
  --output /srv/wildstone/config/platform/caddy/wildstone.dnsmasq.conf

sudo install -d -m 0700 /var/backups/wildstone-dnsmasq
if sudo test -e /etc/dnsmasq.d/wildstone.conf; then
  sudo cp --archive /etc/dnsmasq.d/wildstone.conf \
    /var/backups/wildstone-dnsmasq/wildstone.conf
else
  sudo rm -f /var/backups/wildstone-dnsmasq/wildstone.conf
fi
sudo install -m 0644 \
  /srv/wildstone/config/platform/caddy/wildstone.dnsmasq.conf \
  /etc/dnsmasq.d/wildstone.conf
sudo dnsmasq --test
sudo systemctl restart dnsmasq
```

Verify each generated hostname directly against dnsmasq and through the normal
client resolver. Every A answer must be exactly `192.168.50.10`; an undeclared
name must not acquire that answer. Then probe each HTTPS route with its expected
application response:

```bash
dig @192.168.50.1 wildstone.home.arpa A +short
dig wildstone.home.arpa A +short
curl --cacert /srv/wildstone/config/platform/caddy/wildstone-local-root.crt \
  --resolve wildstone.home.arpa:443:192.168.50.10 \
  https://wildstone.home.arpa/
```

Other resolver types require a separately reviewed adapter; do not translate the
fragment by hand during this first profile.

The generated fragment is a handoff artifact; generation does not configure a
router, resolver, DHCP server, client, or tailnet. On a LAN, either install the
exact records on the authoritative household resolver and use DHCP resolver distribution
or configure router conditional forwarding for only the selected
namespace. Inventory existing DNS ownership, router support, resolver reachability,
ACLs, loops and overlapping remote subnets before any separately approved change.

## Certificate trust installation

Caddy creates a local root CA in its persisted data directory. After Caddy is
healthy, export only the public certificate and fingerprint it over the trusted
operator channel:

```bash
public_root=/srv/wildstone/config/platform/caddy/wildstone-local-root.crt
temporary_root=$(mktemp "${public_root}.tmp.XXXXXX")
trap 'rm -f -- "$temporary_root"' EXIT
docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml cp \
  caddy:/data/caddy/pki/authorities/local/root.crt "$temporary_root"
openssl x509 -in "$temporary_root" -noout >/dev/null
chown root:root "$temporary_root"
chmod 0644 "$temporary_root"
mv -f -- "$temporary_root" "$public_root"
trap - EXIT
sha256sum "$public_root"
```

On the Caddy host, consume the canonical export path above directly. For a
different qualified Ubuntu client, compare the fingerprint first, then copy
that newly exported public certificate over the trusted operator channel to
`./wildstone-local-root.crt` on the client. The relative path below is the
verified client-side copy, not a second server-side source of truth:

```bash
sudo install -m 0644 ./wildstone-local-root.crt \
  /usr/local/share/ca-certificates/wildstone-local-root.crt
sudo update-ca-certificates
curl --cacert /usr/local/share/ca-certificates/wildstone-local-root.crt \
  https://wildstone.home.arpa/
```

Browsers or devices with independent trust stores need the same public root
installed through their documented certificate-management UI. Never use `curl -k`
as an installation or verification step; that hides both trust and hostname
failures. Never copy the CA private key to a client.

## Owned-domain split DNS

An owned domain uses the same explicit manifest and internal CA in this slice.
Add exact internal A records only for selected Wildstone hostnames, such as the
scrubbed `home.example.invalid` fixture, pointing to the private ingress.
Unrelated names continue to use their existing public answers. Verify both the
household resolver and a normal client as in the LAN procedure. This mode does
not claim public trust and does not make Caddy internet-reachable.

A future public-certificate mode requires a separately reviewed ACME and secret
custody design; the official Caddy image does not include arbitrary DNS
provider modules.

## Optional Tailscale access

Tailscale does not change route manifests or broaden Caddy to all interfaces.
Choose one qualified path:

- advertise only the private LAN subnet containing the ingress address from an
  approved subnet router; or
- bind an additional explicitly reviewed Tailscale address in a separate
  Compose override.

In the Tailscale DNS settings, use a restricted nameserver and delegate only the selected private suffix
(`home.arpa` or the owned-domain suffix) to the household resolver. Approve the
minimum subnet route, verify a remote client can route to the returned private
address, and run the trusted HTTPS probe. Do not advertise unrelated LAN
subnets or replace the client's global resolver.

MagicDNS does not accept arbitrary application records. Two later designs are
possible from the same manifest: keep identical LAN answers plus a qualified subnet route, or
generate explicit LAN/Tailscale DNS views when routing requires different
answers. The current Compose project binds Caddy to the confirmed RFC 1918 ingress address only.
Returning a Tailscale IP from DNS will not make Caddy listen on that Tailscale address.
Direct tailnet ingress requires a separately approved explicit bind, ownership
and firewall review; never relax the production bind to all interfaces or an
arbitrary `100.64.0.0/10` address.
Exit-node behavior and remote subnet overlap are discovery items, not assumed
features. This repository does not configure router or tailnet state and does
not ship a DNS service.

Rollback removes the suffix delegation and route approval first, verifies that
the remote client no longer receives the private answer, and then removes any
separate Tailscale bind override. LAN access remains unchanged.

## DNS rollback

Stop route changes first. Restore exactly the fragment captured by the install
procedure, or remove the Wildstone fragment when no prior fragment existed.
Test the full resolver configuration before restarting dnsmasq, then verify the old answer
or NXDOMAIN both directly and through a normal client:

```bash
if sudo test -e /var/backups/wildstone-dnsmasq/wildstone.conf; then
  sudo cp --archive /var/backups/wildstone-dnsmasq/wildstone.conf \
    /etc/dnsmasq.d/wildstone.conf
else
  sudo rm -f /etc/dnsmasq.d/wildstone.conf
fi
sudo dnsmasq --test
sudo systemctl restart dnsmasq
dig @192.168.50.1 wildstone.home.arpa A +short
dig wildstone.home.arpa A +short
```

After DNS rollback is verified, remove the corresponding route from the
manifest, render and validate Caddy, run `check-aliases`, and reload Caddy. Do
not delete `/srv/wildstone` during routing rollback.

## Certificate trust rollback

After DNS no longer directs clients to the retired route, remove only the
fingerprinted Wildstone root. On Ubuntu:

```bash
sudo rm /usr/local/share/ca-certificates/wildstone-local-root.crt
sudo update-ca-certificates --fresh
```

Remove the same fingerprint from any browser-specific or device trust store,
then confirm the old certificate is no longer trusted. Preserve Caddy's data
and its encrypted off-host backup unless a separately approved CA-rotation or
data-destruction procedure applies.

## Break-glass access

DNS failure does not require publishing an application port. Preserve Host and
TLS SNI with a temporary client-side mapping. On the Caddy host, use the
canonical export directly; on a remote client, set `wildstone_root` to the
freshly transferred, fingerprint-verified public certificate described above:

```bash
wildstone_root=/srv/wildstone/config/platform/caddy/wildstone-local-root.crt
curl --cacert "$wildstone_root" \
  --resolve wildstone.home.arpa:443:192.0.2.10 \
  https://wildstone.home.arpa/
```

From SSH on the designated host, direct Compose remains independent of Homarr,
shared sign-in, and Arcane:

```bash
docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml ps
docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml logs caddy
docker compose --env-file /srv/wildstone/config/platform/caddy/compose.env \
  -f platform/caddy/compose.yaml restart caddy
```

Use `docker compose exec` or an SSH-local diagnostic container on the routing
network to inspect an upstream. If temporary direct application access is
unavoidable, use a reviewed override bound only to `127.0.0.1`, reach it
through an SSH tunnel, and remove the override immediately afterward. Never
weaken the normal project by adding a permanent LAN-wide application port.

## Local verification

These short forms are useful after the environment and Compose file are already selected:

```bash
docker compose config
docker compose logs caddy
docker compose restart caddy
curl --resolve wildstone.home.arpa:443:192.0.2.10 https://wildstone.home.arpa/
```

The full repository checks are:

```bash
python3 -m unittest discover -s platform/caddy/tests -p 'test_*.py' -v
python3 platform/caddy/tests/real_caddy_smoke.py
python3 tools/architecture/check_boundaries.py
python3 tools/architecture/check_compose.py
git diff --check
```

The real smoke starts isolated fixture upstreams and the pinned Caddy image,
then verifies trusted HTTPS, HTTP redirect, explicit app isolation, owned-domain
routing, unknown-host denial, SNI/Host mismatch denial, unavailable-upstream
502, untrusted-CA refusal, private admin access, distinct Docker-assigned smoke
ports, an atomically replaced route through in-container validate/reload plus
restore/reload, and CA persistence across forced Caddy container recreation.
