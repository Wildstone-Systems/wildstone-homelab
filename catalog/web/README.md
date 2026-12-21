# Local comparison-row catalog and basic installer

From the repository root, browse without runtime access:

```sh
python3 -B -m catalog.web_server --port 8765
```

For actual **Audiobookshelf-only** installation, use the same trusted backend
JSON as the shared terminal installer:

```sh
python3 -B -m catalog.web_server --port 8765 --backend-config /absolute/private/backend.json
```

Open exactly `http://127.0.0.1:8765`. Stop with Ctrl-C. No frontend build is
required. The UI is **not bundled into the foundation installer**. Read-only
browsing uses the Python standard library; configured installation additionally
requires the backend dependencies and prerequisites in
[`../INSTALLATION.md`](../INSTALLATION.md), including PyYAML 6.0.3 and direct
Compose 2.40.3. Starting the UI does not install tools, prepare storage, create
networks or prove host qualification.

## Operator and configuration boundary

This is a foreground **trusted-local-operator tool**, not an authenticated
multi-user administration service. Access to the backend/Docker is effectively
host administration. Run it only where local OS accounts and the browser are
trusted administrators. Do not expose it on LAN/public listeners, reverse
proxies or shared port forwards. There is no OIDC, household account login or
claim that loopback authenticates an individual OS user. Stop the listener when
finished. A deployment requiring untrusted local users or remote multi-user
access needs a separate narrow operator-authentication design before use.

The backend file must be an absolute, current-user-owned regular `0600` file,
using the existing catalog CLI's bounded private-file and closed-JSON loader.
The CLI currently has no public configuration-loader function; the HTTP module
reuses its existing helpers, not a new permissive parser. Backend paths, tools,
Docker endpoint, credentials and credential selectors cannot be configured over
HTTP and are never serialized into the frontend configuration DTO. Basic v2
requires no Homarr credential or provider. Supply the existing private `0700`
`install_state_root` for deployment and keep that same root on every restart.

A configured backend selects **its own** catalog/source. Combining
`--backend-config` with `--catalog-path` or `--source-root` refuses. Without a
backend, those latter trusted CLI options can select a descriptive catalog;
all installer controls remain disabled and all operation endpoints refuse.
The catalog is loaded before binding and is a startup snapshot. Restart after
reviewed catalog changes; stale request revisions still refuse in the backend.

## Human workflow

1. Choose **Configure & install** on the Audiobookshelf comparison row. Only
   this bundled controller selection executes. The other five candidates remain
   disabled with concrete reasons; visibility is not qualification.
2. Supply canonical absolute host paths for **every declared binding ID** and
   a supported canonical timezone. Paths are not silently normalized. The
   observing host and catalog-declared application origin are read-only. Four
   app-owned leaves and two existing read-only archive mountpoints retain their
   catalog owner/mode/mount requirements. No account, library or integration
   setup is a prerequisite.
3. **Review publication plan** performs backend preflight. Read the entire
   returned artifact, including exact file hashes/modes, Git, images, paths,
   route and recovery limitations. The browser displays the original JSON text,
   preserving 64-bit filesystem facts rather than rounding them through
   JavaScript Numbers. It does not modify or recalculate the plan/digest.
4. Check **I reviewed this exact plan…**, then click **Approve publication
   only**. The approval is constructed only by this separate explicit click,
   using that displayed stage/request/plan digest. Editing configuration
   invalidates review. Publication never deploys and never installs Caddy routes.
5. The client fetches fresh request status after execution. Only an observed
   `published` request enables **Review fresh deployment plan**. Click it to
   obtain a new plan bound to the exact publication/current facts.
6. Review that complete fresh plan, check its separate confirmation and click
   **Approve deployment only**. A publication approval cannot deploy. There is
   no combined action, automatic next-stage plan or implicit approval.
7. Read the separate operation response and fresh status. `complete` means
   basic runtime readiness, **not URL readiness or account setup**. The handoff
   keeps the planned URL **unverified**, manual setup **pending**, app-owned
   backup roots and external media inventory visible. When the separate
   `private_access.status` is `available`, the handoff displays the current
   host-side IPv4:80 and an operator-started SSH command. On your trusted client,
   replace `SSH_USER@SSH_HOST` with your authorized SSH login to **this Docker
   host**, never its catalog `host_…` ID. Verify the host-key fingerprint through
   a trusted channel; do not disable checking. Run the supplied command in the
   foreground and open `http://127.0.0.1:18765` on that same client. Keep the
   terminal open; Ctrl-C closes the tunnel. For a local port conflict, stop the
   failed attempt and change only the loopback client port 18765 in both the
   command and URL to an unused port. Do not bind LAN/`0.0.0.0` or kill unfamiliar
   processes. Fetch fresh status and restart the tunnel after recreation or a
   stale/failed connection. Missing endpoint authority or failed native status
   probing reports **private access unavailable** without replaying deployment
   or changing receipts. Native account setup, off-host backup and tested restore
   remain separate work. See the [full tunnel contract](../INSTALLATION.md#operator-started-private-first-run-tunnel-v2).

The documented loopback SSH-forward software path passed isolated qualification
(evidence below) and is the supported private first-run path. The host-side
anonymous native status probe is bounded/read-only, but your
actual client SSH connection remains unverified. `ssh_forward_status: "unverified"`
and `operator_handoff_usable: false` are per-client observations, not a software
qualification failure or a claim that you connected. Software qualification must
not coerce these fields to success. A test-only HTTP relay alone cannot qualify
the SSH path. Before connecting, confirm forwarding is authorized and the host key
is trusted. If denied, stop and ask your host operator;
do not change server policy or disable trust checks to obtain access.
No SSH service management, host port, Caddy route, DNS or CA change is performed.
The planned HTTPS hostname is not the localhost tunnel URL and stays unverified.

The backend revalidates approvals under its existing lock. Changes require a
new plan/approval. A refused plan can be corrected without writes. An unknown
transport outcome disables further writes until fresh status; an observed
`recovery_required` stops the workflow. Preserve receipts, configuration, data
and publisher evidence. There is no automatic retry, repair, rollback, update,
uninstall or evidence deletion.

The nonsecret last submitted request (including its stable request/service IDs,
selected paths and options) is saved in browser local storage, **not approvals,
plans, secrets or claimed outcomes**. Reloading restores the request and requires
fresh status before planning again. A request handoff is also visible in the
drawer. Copy it to a private `0600` file to use the shared CLI's `install-status`
if browser storage is unavailable. Keep the same backend/state root. Do not
create a new request or delete receipts to bypass uncertain recovery.

## Observations and HTTP contract

`candidates.json` is descriptive. The selected bundled catalog controls shipped
membership, revision/digest, declared binding IDs/policy and origin. The catalog
DTO does not inspect the daemon or infer an installation count. The Installed
tab shows only **actual fresh status for this page's submitted request**, with
an observation timestamp, never a fabricated full-host inventory. Unknown is
not healthy, absent or zero. Old observations can become stale.

Exact GET routes: `/`, `/app.js`, `/install.js`, `/style.css`, `/api/catalog`.
There is no directory server, arbitrary file route or query configuration.
Exact POST routes:

| Route | Closed body | Effect |
| --- | --- | --- |
| `/api/install/plan/publish` | Existing v2 request | Publication preflight/plan |
| `/api/install/plan/deploy` | Same v2 request | Fresh deployment preflight/plan |
| `/api/install/execute` | `{"request": <v2 request>, "approval": <v1 approval>}` only | One explicitly approved stage |
| `/api/install/status` | Same v2 request | Fresh request-scoped observation |

The server binds only literal IPv4 loopback and requires exactly one
`Host: 127.0.0.1:<bound-port>`. Mutations/status POSTs additionally require the
exact same-origin `Origin` and the custom **non-simple**
`X-Wildstone-Operator: 1` header. `Sec-Fetch-Site`, when supplied, must be exactly
`same-origin`; native non-browser clients may omit it but cannot omit Origin or
the custom header. This header is CSRF protection, **not an authentication
credential**. Cross-site and same-site-other-origin requests refuse. No CORS or
preflight access is provided. GETs also reject foreign Origin/Fetch-Site.

POSTs require exactly one `Content-Type: application/json` and positive decimal
Content-Length, no transfer encoding. Bodies have a total five-second read
deadline. Requests are at most 16 KiB; execute envelopes at most 20 KiB, with
separate 16 KiB request / 2 KiB approval bounds and closed duplicate-rejecting
JSON. No browser field selects a command, executable, adapter, authority file
or credential path. The controller/backend enforce exact request/approval
schemas and selected policy. Responses forbid caching/framing, use a self-only
CSP, and provide no permissive CORS. Backend exceptions return redacted unknown
outcomes rather than private details or fabricated success.

### Isolated basic-install software-path evidence

The first complete opted-in isolated manual development experiment,
[run 50745779997](https://github.com/Wildstone-Systems/wildstone-homelab/actions/runs/50745779997),
passed at exact commit
[`eff3c064da110d3dd85e47a9b895d013cea4d919`](https://github.com/Wildstone-Systems/wildstone-homelab/commit/eff3c064da110d3dd85e47a9b895d013cea4d919).
This covers the isolated basic installation, real documented loopback SSH
forward, native first-run access without account initialization, port-conflict
handling, UI restart/fresh status, duplicate read-back and owned cleanup.
It is software-path qualification, not evidence that your client connected or
that the planned HTTPS endpoint works, and not whole-product release clearance.
Full required CI, endpoint recreation/rediscovery qualification, repeated-run
reliability and independent spec/quality review remain delivery gates. Recreation
is the next isolated slice, not a result established by this first pass. Actual
client SSH access and planned HTTPS remain unverified; no household installation,
full-host inventory or legacy Homarr integration qualification is claimed.

## Repeatable verification (synthetic runtime only)

Fast transport/read-only coverage:

```sh
python3 -B -m unittest catalog.tests.test_catalog_web catalog.tests.test_web_install_http.HTTPTests -v
# Fake-only native endpoint/probe + actual install.js in Node with fake DOM/HTTP:
python3 -B -m unittest catalog.tests.test_private_access catalog.tests.test_private_access_ui -v
node --check catalog/web/app.js
node --check catalog/web/install.js
python3 tools/architecture/check_boundaries.py
git diff --check
```

Bounded real-controller HTTP workflow, **disposable Git + real Compose render +
explicitly synthetic Docker/Compose execution**, no live daemon:

```sh
python3 -B -m unittest catalog.tests.test_web_install_http.WorkflowTests.test_real_controller_http_basic_workflow_with_synthetic_runtime -v
```

Optional Chromium tests require Playwright (tested with 1.66.1), PyYAML 6.0.3,
and Chromium. Install these in a disposable test environment, not production.
`python -m playwright install chromium` can supply its browser; alternatively
set `CATALOG_CHROMIUM` to an already installed Chromium executable:

```sh
CATALOG_BROWSER_TEST=1 python3 -B -m unittest catalog.tests.test_web_install_http.BrowserSafetyTests -v
CATALOG_BROWSER_TEST=1 python3 -B -m unittest catalog.tests.test_web_install_http.WorkflowTests.test_browser_separate_approvals_reload_and_fresh_status -v
```

`CATALOG_SCREENSHOT=/absolute/scratch/evidence.png` optionally saves the full
workflow screenshot. The browser workflow drives the actual Python HTTP server
and unchanged controller: configure, exact JSON/digest review (including 64-bit
facts), two explicit approvals, publication without Compose up, reload with
stable request ID, fresh deployment review, synthetic runtime completion, fresh
status/handoff and unhealthy-runtime recovery stop. Browser safety fixtures
exercise refusal/correction, redacted unknown outcomes, recovery stop, installed
observation limits, read-only search and 390px layout.

Run publication fixtures sequentially in bounded batches. They can fail closed
under load; do not widen production deadlines to make them pass. **These tests
are not live application qualification.** The earlier legacy v1/Homarr
software-QEMU publisher deadline blocker is separate from the successful isolated
basic-install software-path experiment above. No shared-host mutation, household
installation, full-host inventory, actual operator-client connection or verified
planned HTTPS URL is claimed. The remaining delivery gates above still apply.
