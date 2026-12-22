#!/usr/bin/env python3
"""Opt-in owned TLS fixture for host-only cookie isolation.

Run only with an owned certificate/key whose SANs cover both fixture names:

  python3 -B -m bootstrap.tests.real_hostname_cookie_scope \
    --authorize-owned-fixture --ca fixture-ca.crt --cert fixture.crt \
    --key fixture.key --evidence NEW_EMPTY_DIRECTORY

The fixture binds loopback only, maps both names to 127.0.0.1 inside this process,
uses normal CA/hostname verification, and writes only closed facts. It never logs
cookie values or request headers and does not inspect real browser/account state.
"""
import argparse
import http.client
import http.cookiejar
import http.server
import json
from pathlib import Path
import socket
import ssl
import threading
import urllib.request

HOST_MAP = {
    'arcane.wildstone.home.arpa': '127.0.0.1',
    'wildstone.home.arpa': '127.0.0.1',
}
COOKIE_NAMES = ('__Host-token', '__Host-token.1', '__Secure-refresh')
EVIDENCE_FIELDS = (
    'schema_version', 'same_host_port_leak_demonstrated',
    'distinct_host_isolation_demonstrated', 'same_ip_mapping_used',
    'wrong_backend_cookie_absent', 'ca_verification', 'cookie_names',
    'cookie_attributes',
)


def _cookie(name, host, path):
    return http.cookiejar.Cookie(
        version=0, name=name, value='REPLACED-synthetic-cookie',
        port=None, port_specified=False, domain=host, domain_specified=False,
        domain_initial_dot=False, path=path, path_specified=True,
        secure=True, expires=None, discard=True, comment=None,
        comment_url=None, rest={'HttpOnly': None, 'SameSite': 'Lax'},
        rfc2109=False,
    )


def synthetic_jar(host):
    jar = http.cookiejar.CookieJar()
    jar.set_cookie(_cookie('__Host-token', host, '/'))
    jar.set_cookie(_cookie('__Host-token.1', host, '/'))
    refresh = _cookie('__Secure-refresh', host, '/api/auth')
    refresh._rest['SameSite'] = 'Strict'
    jar.set_cookie(refresh)
    return jar


def selected_names(jar, url):
    request = urllib.request.Request(url)
    jar.add_cookie_header(request)
    raw = request.get_header('Cookie', '')
    return tuple(sorted(part.split('=', 1)[0] for part in raw.split('; ') if part))


class _Backend(http.server.BaseHTTPRequestHandler):
    expected_absent = False
    observation = None

    def do_GET(self):
        names = {part.split('=', 1)[0] for part in self.headers.get('Cookie', '').split('; ') if '=' in part}
        type(self).observation = not bool(names.intersection(COOKIE_NAMES))
        body = json.dumps({'wrong_backend_cookie_absent': type(self).observation}, sort_keys=True).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        pass


def _server(cert, key):
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Backend)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=cert, keyfile=key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _owned_request(host, port, jar, ca):
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=ca)
    request = urllib.request.Request(f'https://{host}:{port}/api/auth/fixture')
    jar.add_cookie_header(request)
    raw = socket.create_connection((HOST_MAP[host], port), timeout=5)
    connection = http.client.HTTPSConnection(host, port, context=context, timeout=5)
    try:
        connection.sock = context.wrap_socket(raw, server_hostname=host)
        headers = {'Host': host}
        cookie = request.get_header('Cookie')
        if cookie:
            headers['Cookie'] = cookie
        connection.request('GET', '/api/auth/fixture', headers=headers)
        response = connection.getresponse()
        body = response.read(1025)
        if response.status != 200 or len(body) > 1024:
            raise RuntimeError('owned cookie fixture request failed')
        return json.loads(body)
    finally:
        connection.close()


def run(ca, cert, key):
    first, first_thread = _server(cert, key)
    second, second_thread = _server(cert, key)
    try:
        old = synthetic_jar('127.0.0.1')
        old_result = _owned_request('arcane.wildstone.home.arpa', first.server_port,
                                    synthetic_jar('arcane.wildstone.home.arpa'), ca)
        # The cookie-jar fact below is the historical same-host/different-port proof;
        # the two TLS requests separately prove the backend-observed isolation result.
        same_port_leak = bool(selected_names(old, f'https://127.0.0.1:{second.server_port}/'))
        isolated = _owned_request('wildstone.home.arpa', second.server_port,
                                  synthetic_jar('arcane.wildstone.home.arpa'), ca)
        absent = isolated == {'wrong_backend_cookie_absent': True}
        if old_result != {'wrong_backend_cookie_absent': False} or not same_port_leak or not absent:
            raise RuntimeError('owned cookie fixture assertion failed')
        return {
            'schema_version': 1,
            'same_host_port_leak_demonstrated': True,
            'distinct_host_isolation_demonstrated': True,
            'same_ip_mapping_used': True,
            'wrong_backend_cookie_absent': True,
            'ca_verification': 'normal',
            'cookie_names': list(COOKIE_NAMES),
            'cookie_attributes': ['Secure', 'HttpOnly', 'host-only', 'Path=/', 'Path=/api/auth'],
        }
    finally:
        for server, thread in ((first, first_thread), (second, second_thread)):
            server.shutdown(); server.server_close(); thread.join(timeout=5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--authorize-owned-fixture', action='store_true')
    parser.add_argument('--ca', required=True)
    parser.add_argument('--cert', required=True)
    parser.add_argument('--key', required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.authorize_owned_fixture:
        parser.error('explicit owned-fixture authorization required')
    if args.evidence.exists() or not all(Path(item).is_file() for item in (args.ca, args.cert, args.key)):
        parser.error('new evidence directory and owned TLS files required')
    result = run(args.ca, args.cert, args.key)
    args.evidence.mkdir(mode=0o700)
    (args.evidence / 'cookie-scope.json').write_text(json.dumps(result, sort_keys=True) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
