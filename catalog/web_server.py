"""Local, read-only catalog browser. No installer or runtime access.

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


def catalog_document(catalog_path=DEFAULT_CATALOG, source_root=None):
    """Project public descriptive data; never serialize backend configuration."""
    path = Path(catalog_path).resolve()
    source = Path(source_root).resolve() if source_root else path.parent
    catalog = BundledCatalog.from_json(path.read_bytes(), source)
    projects = {p.catalog_project_id: p for p in catalog.projects}
    apps = []
    for candidate in json.loads((ASSETS / 'candidates.json').read_text()):
        project = projects.get(candidate['id'])
        bindings = []
        if project:
            metadata = json.loads((source / project.template_root / project.metadata_template).read_text())
            # Deliberately omit host paths, credentials, evidence and deployment IDs.
            bindings = [{key: binding[key] for key in (
                'id', 'target', 'kind', 'read_only', 'create_policy', 'uid', 'gid',
                'mode', 'mountpoint_required',
            )} for binding in metadata.get('installation', {}).get('bindings', [])]
        apps.append({**candidate, 'bundled': project is not None,
                     'pending_reason': None if project else candidate['pending_reason'],
                     'catalog_revision': project.catalog_project_version if project else None,
                     'bindings': bindings, 'installed': 'unknown', 'runtime': 'unknown',
                     'qualification': 'Not observed by this browser; bundled does not mean qualified on this host.',
                     'install_enabled': False,
                     'disabled_reason': 'Installation backend wiring pending; read-only browser.' if project else candidate['pending_reason']})
    return {'schema_version': 1, 'catalog_id': catalog.catalog_id,
            'catalog_version': catalog.catalog_version, 'apps': apps,
            'installed': 'unknown', 'runtime': 'unknown',
            'observation_reason': 'No installation inventory or runtime backend is connected.'}


class CatalogHandler(BaseHTTPRequestHandler):
    """Exact route allowlist, with no filesystem-path translation or writes."""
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
                  '/style.css': ('style.css', 'text/css')}
        entry = assets.get(self.path)
        if entry is None:
            self._reply(404, b'Not found.\n')
            return
        filename, content_type = entry
        self._reply(200, (ASSETS / filename).read_bytes(), content_type + '; charset=utf-8')

    def _method_not_allowed(self):
        self._reply(405, b'Read-only catalog; only GET is supported.\n')

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _method_not_allowed


def create_server(*, host='127.0.0.1', port=8765, catalog_path=DEFAULT_CATALOG, source_root=None):
    """Load trusted catalog before binding; only literal IPv4 loopback is allowed."""
    if host != '127.0.0.1':
        raise ValueError('catalog browser must bind to 127.0.0.1')
    document = catalog_document(catalog_path, source_root)
    server = ThreadingHTTPServer((host, port), CatalogHandler)
    server.catalog_bytes = json.dumps(document, ensure_ascii=False).encode('utf-8')
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--catalog-path', type=Path, default=DEFAULT_CATALOG,
                        help='trusted operator catalog; never selectable by browser')
    parser.add_argument('--source-root', type=Path, help='trusted bundled source root')
    args = parser.parse_args(argv)
    try:
        server = create_server(port=args.port, catalog_path=args.catalog_path, source_root=args.source_root)
    except (OSError, ValueError):
        print('Catalog browser refused: catalog unavailable/invalid or local port unavailable.', file=sys.stderr)
        return 2
    print(f'Read-only catalog: http://127.0.0.1:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
