# Local catalog browser (read-only)

From the repository root:

```sh
python3 -B -m catalog.web_server --port 8765
```

Open the exact printed `http://127.0.0.1:8765` URL. Stop with Ctrl-C. No package
installation or frontend build is required; Python standard library and browser
JavaScript are sufficient. The browser is not bundled into the foundation installer.

This transport binds only to literal IPv4 loopback. It has no remote-bind flag,
Docker socket, credentials, installer execution or mutation endpoints. It is a
local operator tool, not an authenticated multi-user administration service. Do
not publish it through a proxy or port forward. Local account access is the trust
boundary; no login framework is introduced for public descriptive data.

## Authority and observations

- `candidates.json` supplies six descriptive starter candidates and concrete
  reasons why unshipped entries are unavailable. These requirements describe
  intended minimal profiles, not qualified deployment specifications.
- The selected bundled catalog determines whether an entry is shipped and its
  **catalog-entry revision**, not an invented upstream application version.
  The current default catalog ships only Audiobookshelf. Its six storage-policy
  rows are read from the bundled project metadata, not duplicated in the UI.
- The DTO reports installed and runtime state as **unknown**. It neither scans
  the filesystem nor reads receipts, Git deployment repositories or a daemon.
  Bundled definitions do not establish successful installation or current-host
  qualification. This browser does not assert new live qualification evidence.
- Search and categories work locally over the DTO. The Installed tab explains
  that the inventory is unavailable; it does not equate unknown with zero.
- All install, plan and approval controls are disabled with a reason. Native
  first-run setup, private exposure and backup handoffs remain explicit. There
  is no simulated progress, completion, host selection, OIDC, provisioning,
  dashboard prerequisite, update or uninstall workflow.

An operator can select a reviewed catalog using trusted command-line
`--catalog-path /absolute/catalog.json --source-root /absolute/bundled` options.
No HTTP query or request body can select a file, source root, host or backend.
The catalog is schema-validated and loaded **before** the listener is created;
restart the server to pick up catalog changes. The API is a startup snapshot.

## Read-only HTTP contract

Only `GET /`, `GET /app.js`, `GET /style.css` and `GET /api/catalog` exist.
The JSON DTO has `schema_version: 1`, catalog identity/revision, six `apps`,
explicit unknown observation fields and an observation reason. Each app exposes
only descriptive metadata, selected catalog-entry revision, projected storage
policy, unknown observations and disabled-action reasons. It does not expose
host paths, secret references, credentials or deployment evidence. Assets use
an exact allowlist, not a general directory server. Even `candidates.json` is
not separately served.

Unknown paths and all query-bearing routes return 404; write methods return
405. The exact local Host and same-origin Origin/Fetch-Site are checked. There
is no permissive CORS. Responses disable caching, forbid framing, and apply a
self-only CSP. These read-only protections are **not** qualification for future
privileged install endpoints; those require separate backend integration and
approval/CSRF review.

## Verification

```sh
python3 -B -m unittest catalog.tests.test_catalog_web -v
node --check catalog/web/app.js
python3 tools/architecture/check_boundaries.py
git diff --check
```

Tests use temporary catalogs and owned loopback HTTP servers only; no runtime
tools, live containers or household services are accessed. They cover selected
catalog authority, pending/unknown semantics, storage-policy projection,
invalid catalog refusal before binding, allowlisted assets/API, disabled
controls, request-path rejection, write-method rejection and local origin/bind
restrictions.

Browser exercise on the real Python server: six comparison rows; search for
`music` returns Navidrome; Video category returns Jellyfin and Seerr; no-match
empty state; Installed tab explicitly unknown; detail drawer shows all six ABS
storage policies; keyboard tab arrows, native Enter activation, Escape dismissal
and opener focus restoration; initial Tab moves to the drawer documentation
link. Layouts at 1440, 768, 390 and 320 CSS pixels showed no horizontal document
overflow. This was a Chromium exercise, not cross-browser/screen-reader or live
installer qualification. No shared runtime was changed.
