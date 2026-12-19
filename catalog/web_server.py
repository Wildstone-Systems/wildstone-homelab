"""Loopback administrator catalog; read-only unless --backend-config is supplied.

Run: python3 -B -m catalog.web_server [--port 8765]
The optional catalog paths are trusted operator configuration, never HTTP input.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import argparse
import json
import sys

from catalog.schema import BundledCatalog

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / 'web'
DEFAULT_CATALOG = ROOT / 'bundled' / 'catalog-v1.json'


def catalog_document(catalog_path=DEFAULT_CATALOG, source_root=None, *, designated_host=None):
    """Project public descriptive data; never serialize backend configuration."""
    path = Path(catalog_path).resolve()
    source = Path(source_root).resolve() if source_root else path.parent
    catalog = BundledCatalog.from_json(path.read_bytes(), source)
    projects = {p.catalog_project_id: p for p in catalog.projects}
    apps = []
    for candidate in json.loads((ASSETS / 'candidates.json').read_text()):
        project = projects.get(candidate['id'])
        bindings = []
        metadata = {}
        if project:
            metadata = json.loads((source / project.template_root / project.metadata_template).read_text())
            # Deliberately omit host paths, credentials, evidence and deployment IDs.
            bindings = [{key: binding[key] for key in (
                'id', 'target', 'kind', 'read_only', 'create_policy', 'uid', 'gid',
                'mode', 'mountpoint_required',
            )} for binding in metadata.get('installation', {}).get('bindings', [])]
        enabled = bool(designated_host and project and candidate['id'] == 'audiobookshelf')
        if not project:
            disabled_reason = candidate['pending_reason']
        elif candidate['id'] != 'audiobookshelf':
            disabled_reason = 'This entry has no enabled installation controller.'
        else:
            disabled_reason = None if enabled else 'No private installation backend configured; read-only browser.'
        apps.append({**candidate, 'bundled': project is not None,
                     'pending_reason': None if project else candidate['pending_reason'],
                     'catalog_revision': project.catalog_project_version if project else None,
                     'catalog_digest': project.catalog_project_digest if project else None,
                     'application_origin': ('https://' + metadata['routes'][0]['hostname']) if project else None,
                     'bindings': bindings, 'installed': 'unknown', 'runtime': 'unknown',
                     'qualification': 'Not observed by this browser; bundled does not mean qualified on this host.',
                     'install_enabled': enabled,
                     'disabled_reason': disabled_reason})
    return {'schema_version': 1, 'catalog_id': catalog.catalog_id,
            'designated_host': designated_host, 'backend_configured': designated_host is not None,
            'catalog_version': catalog.catalog_version, 'apps': apps,
            'installed': 'unknown', 'runtime': 'unknown',
            'observation_reason': ('Request-scoped status is available after submission; no full-host inventory is connected.'
                                   if designated_host else 'No installation inventory or runtime backend is connected.')}


class CatalogHandler(BaseHTTPRequestHandler):
    """Exact asset/operation routes; only the controller can invoke backend work."""
    server_version = 'WildstoneCatalog/1'
    sys_version = ''

    def log_message(self, format, *args):
        # Do not echo arbitrary request paths or headers into operator logs.
        pass

    def _reply(self, status, body, content_type='text/plain; charset=utf-8'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        self.send_header('Content-Security-Policy', "default-src 'self'; connect-src 'self'; img-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        port = self.server.server_port
        authority = f'127.0.0.1:{port}'
        if (self.headers.get_all('Host') != [authority]
                or self.headers.get_all('Origin', []) not in ([], [f'http://{authority}'])
                or self.headers.get('Sec-Fetch-Site') not in (None, 'none', 'same-origin')):
            self._reply(403, b'Local same-origin access only.\n')
            return
        if self.path == '/api/catalog':
            self._reply(200, self.server.catalog_bytes, 'application/json; charset=utf-8')
            return
        assets = {'/': ('index.html', 'text/html'),
                  '/app.js': ('app.js', 'text/javascript'),
                  '/install.js': ('install.js', 'text/javascript'),
                  '/style.css': ('style.css', 'text/css')}
        entry = assets.get(self.path)
        if entry is None:
            self._reply(404, b'Not found.\n')
            return
        filename, content_type = entry
        self._reply(200, (ASSETS / filename).read_bytes(), content_type + '; charset=utf-8')

    def _method_not_allowed(self):
        self._reply(405, b'Method or operation not supported.\n')

    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _method_not_allowed

    def do_POST(self):
        if self.path not in {'/api/install/plan/publish', '/api/install/plan/deploy',
                             '/api/install/execute', '/api/install/status'}:
            self._method_not_allowed()
            return
        authority = f'127.0.0.1:{self.server.server_port}'
        if (self.headers.get_all('Host') != [authority]
                or self.headers.get_all('Origin') != [f'http://{authority}']
                or self.headers.get_all('Sec-Fetch-Site', []) not in ([], ['same-origin'])
                or self.headers.get_all('X-Wildstone-Operator') != ['1']):
            self._reply(403, b'Local same-origin operator access only.\n')
            return
        if self.headers.get_all('Content-Type') != ['application/json']:
            self._reply(415, b'JSON required.\n')
            return
        lengths = self.headers.get_all('Content-Length', [])
        if (self.headers.get_all('Transfer-Encoding') or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit()
                or len(lengths[0]) > 6 or int(lengths[0]) < 1):
            self._reply(400, b'One bounded Content-Length required.\n')
            return
        length = int(lengths[0])
        limit = 20480 if self.path == '/api/install/execute' else 16384
        if length > limit:
            self._reply(413, b'Installation input too large.\n')
            return
        if self.server.controller is None:
            self._reply(503, b'Installation backend unavailable.\n')
            return
        from catalog.schema import load_bounded_json
        import time
        try:
            # Total body deadline, not a renewed timeout for each trickled byte.
            deadline = time.monotonic() + 5
            chunks = []
            remaining = length
            while remaining:
                seconds = deadline - time.monotonic()
                if seconds <= 0:
                    raise TimeoutError
                self.connection.settimeout(seconds)
                chunk = self.rfile.read1(remaining)
                if not chunk:
                    raise ValueError
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b''.join(chunks)
            if self.path == '/api/install/execute':
                value = load_bounded_json(raw)
                if (type(value) is not dict or set(value) != {'request', 'approval'}
                        or type(value['request']) is not dict or type(value['approval']) is not dict):
                    raise ValueError
                request = json.dumps(value['request'], ensure_ascii=False, separators=(',', ':')).encode()
                approval = json.dumps(value['approval'], ensure_ascii=False, separators=(',', ':')).encode()
                if len(request) > 16384 or len(approval) > 2048:
                    raise ValueError
        except (ValueError, OSError, UnicodeError):
            self._reply(400, b'Installation input refused.\n')
            return
        try:
            if self.path.startswith('/api/install/plan/'):
                result = self.server.controller.plan(raw, stage=self.path.rsplit('/', 1)[1])
            elif self.path == '/api/install/status':
                result = self.server.controller.status(raw)
            else:
                result = self.server.controller.execute(request, approval)
            body = json.dumps(result, ensure_ascii=False, indent=2).encode()
        except Exception:
            # Do not leak private backend paths or exception details. A failed
            # transport after execution is unknown, never evidence of no effects.
            self._reply(503, b'{"result":"unknown","state":"unknown","reason":"Backend unavailable; fetch fresh status before any further action."}',
                        'application/json; charset=utf-8')
            return
        self._reply(200, body, 'application/json; charset=utf-8')


def create_server(*, host='127.0.0.1', port=8765, catalog_path=DEFAULT_CATALOG, source_root=None,
                  backend_config=None):
    """Load trusted catalog before binding; only literal IPv4 loopback is allowed."""
    if host != '127.0.0.1':
        raise ValueError('catalog browser must bind to 127.0.0.1')
    if backend_config is not None:
        catalog_path, source_root = backend_config.catalog_path, backend_config.catalog_source_root
    document = catalog_document(catalog_path, source_root,
                                designated_host=backend_config.observing_host if backend_config else None)
    from catalog.web_install import InstallController
    server = ThreadingHTTPServer((host, port), CatalogHandler)
    server.controller = InstallController(backend_config) if backend_config else None
    server.catalog_bytes = json.dumps(document, ensure_ascii=False).encode('utf-8')
    return server


def load_backend_config(path):
    """Reuse the CLI's private regular-file and closed-JSON loader exactly.

    The CLI currently exposes no public configuration-loading function. Keep
    this narrow call to its existing helpers rather than weaken their contract.
    """
    from catalog.__main__ import _read_bounded_regular_path, publication_module
    from catalog.install_operation import BackendConfig
    path = Path(path)
    if not path.is_absolute():
        raise ValueError('absolute private backend file required')
    return BackendConfig(**publication_module._closed_json(
        _read_bounded_regular_path(path, 1024 * 1024)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--catalog-path', type=Path,
                        help='trusted operator catalog; never selectable by browser')
    parser.add_argument('--source-root', type=Path, help='trusted bundled source root')
    parser.add_argument('--backend-config', type=Path, help='absolute private 0600 trusted backend JSON; local operators only')
    args = parser.parse_args(argv)
    try:
        if args.backend_config and (args.catalog_path or args.source_root):
            raise ValueError('backend selects its own catalog')
        config = load_backend_config(args.backend_config) if args.backend_config else None
        server = create_server(port=args.port, catalog_path=args.catalog_path or DEFAULT_CATALOG,
                               source_root=args.source_root, backend_config=config)
    except (OSError, ValueError, TypeError):
        print('Catalog browser refused: catalog unavailable/invalid or local port unavailable.', file=sys.stderr)
        return 2
    mode = 'Administrator installation catalog' if config else 'Read-only catalog'
    print(f'{mode}: http://127.0.0.1:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
