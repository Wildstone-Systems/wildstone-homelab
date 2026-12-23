#!/usr/bin/env python3
"""Opt-in Chromium proof for host-only cookie isolation on owned loopback TLS.

Prerequisites are the reviewed Playwright 1.66.1 Python package, its matching
Playwright Chromium installation, and ``certutil`` from ``libnss3-tools``. Create
an owned CA and leaf certificate whose SANs contain both canonical hosts, then run:

  python3 -B -m bootstrap.tests.real_hostname_cookie_scope \
    --authorize-owned-browser-fixture --ca fixture-ca.crt --cert fixture.crt \
    --key fixture.key --evidence NEW_NONEXISTENT_DIRECTORY

The explicit authorization permits two loopback-only HTTPS listeners, a pinned
headless Chromium process, and a private NSS database below the new evidence
directory. Browser-only host resolver rules map both canonical hosts to owned
127.0.0.1 listeners. TLS and hostname validation remain enabled. The fixture
writes only closed facts; it never exports cookie values or request headers.
"""
import argparse
from contextlib import ExitStack, contextmanager
import http.server
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import threading
from urllib.parse import urlsplit


HOST_MAP = {
    'arcane.wildstone.home.arpa': '127.0.0.1',
    'wildstone.home.arpa': '127.0.0.1',
}
COOKIE_NAMES = ('__Host-token', '__Host-token.1', '__Secure-refresh')
COOKIE_ATTRIBUTES = (
    'Secure', 'HttpOnly', 'host-only', 'Path=/', 'Path=/api/auth',
    'SameSite=Lax:access/chunks', 'SameSite=Strict:refresh',
)
EVIDENCE_FIELDS = (
    'schema_version', 'same_host_port_leak_demonstrated',
    'distinct_host_isolation_demonstrated', 'same_ip_mapping_used',
    'wrong_backend_cookie_absent', 'ca_verification', 'cookie_names',
    'cookie_attributes',
)
_SYNTHETIC_VALUE = 'REPLACED-owned-browser-cookie'


class _Backend(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/set':
            body = json.dumps({'synthetic_cookie_metadata_set': True}).encode()
            self.send_response(200)
            for name in COOKIE_NAMES[:2]:
                self.send_header('Set-Cookie',
                                 f'{name}={_SYNTHETIC_VALUE}; Secure; HttpOnly; SameSite=Lax; Path=/')
            self.send_header('Set-Cookie',
                             f'{COOKIE_NAMES[2]}={_SYNTHETIC_VALUE}; Secure; HttpOnly; SameSite=Strict; Path=/api/auth')
        elif self.path == '/api/auth/fixture':
            # Observe only fixed names and immediately reduce them to closed facts.
            names = {part.split('=', 1)[0] for part in
                     self.headers.get('Cookie', '').split('; ') if '=' in part}
            body = json.dumps({
                'expected_cookie_set_received': names.intersection(COOKIE_NAMES) == set(COOKIE_NAMES),
                'wrong_backend_cookie_absent': not bool(names.intersection(COOKIE_NAMES)),
            }, sort_keys=True).encode()
            self.send_response(200)
        else:
            body = b''
            self.send_response(404)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        pass


def _server(cert, key):
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Backend)
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=cert, keyfile=key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread
    except BaseException:
        server.server_close()
        raise


def _stop_server(server, thread):
    failure = None
    try:
        server.shutdown()
    except BaseException as error:
        failure = error
    try:
        server.server_close()
    except BaseException as error:
        failure = failure or error
    try:
        thread.join(timeout=5)
    except BaseException as error:
        failure = failure or error
    if thread.is_alive():
        raise RuntimeError('owned cookie fixture listener did not stop')
    if failure is not None:
        raise RuntimeError('owned cookie fixture listener cleanup failed') from failure


@contextmanager
def _owned_servers(cert, key, *, factory=_server):
    with ExitStack() as cleanup:
        listeners = []
        for _ in range(2):
            server, thread = factory(cert, key)
            cleanup.callback(_stop_server, server, thread)
            listeners.append((server, thread))
        yield listeners


def _closed_cookie_metadata(cookies):
    """Reduce browser cookies to fixed non-value boundary facts."""
    return {(item['name'], item['domain'], item['path'], item['secure'],
             item['httpOnly'], item['sameSite']) for item in cookies}


def _install_private_trust(home, ca):
    database = home / '.pki/nssdb'
    database.mkdir(parents=True, mode=0o700)
    commands = (
        ('certutil', '-N', '-d', 'sql:' + str(database), '--empty-password'),
        ('certutil', '-A', '-d', 'sql:' + str(database), '-n',
         'wildstone-owned-cookie-fixture', '-t', 'CT,C,C', '-i', str(ca)),
    )
    for command in commands:
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15)


def _closed_json(response):
    if response is None or response.status != 200:
        raise RuntimeError('owned browser cookie fixture request failed')
    document = response.json()
    if not isinstance(document, dict):
        raise RuntimeError('owned browser cookie fixture response invalid')
    return document


def run(ca, cert, key, browser_home):
    if version('playwright') != '1.66.1':
        raise RuntimeError('reviewed Playwright 1.66.1 required')
    if shutil.which('certutil') is None:
        raise RuntimeError('certutil from libnss3-tools required')
    from playwright.sync_api import sync_playwright

    previous_home = os.environ.get('HOME')
    try:
        with _owned_servers(cert, key) as listeners:
            (first, _), (second, _) = listeners
            browser_home.mkdir(mode=0o700)
            os.environ['HOME'] = str(browser_home)
            _install_private_trust(browser_home, ca)
            ports = {first.server_port, second.server_port}
            rules = ','.join('MAP ' + host + ' ' + address for host, address in HOST_MAP.items())
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    headless=True, args=['--host-resolver-rules=' + rules])
                try:
                    context = browser.new_context()

                    def restrict_to_owned_fixture(route):
                        target = urlsplit(route.request.url)
                        if (route.request.method == 'GET' and target.scheme == 'https' and
                                target.hostname in HOST_MAP and target.port in ports and
                                target.path in ('/set', '/api/auth/fixture')):
                            route.continue_()
                        else:
                            route.abort()

                    context.route('**/*', restrict_to_owned_fixture)
                    page = context.new_page()
                    page.set_default_timeout(15000)
                    arcane = 'arcane.wildstone.home.arpa'
                    homarr = 'wildstone.home.arpa'
                    set_result = _closed_json(page.goto(
                        f'https://{arcane}:{first.server_port}/set', wait_until='load'))
                    if set_result != {'synthetic_cookie_metadata_set': True}:
                        raise RuntimeError('owned browser cookie setup failed')

                    # Browser metadata proves Secure/HttpOnly/path, SameSite and
                    # host-only setup; values never enter the closed evidence.
                    cookies = context.cookies()
                    metadata = _closed_cookie_metadata(cookies)
                    expected_metadata = {
                        ('__Host-token', arcane, '/', True, True, 'Lax'),
                        ('__Host-token.1', arcane, '/', True, True, 'Lax'),
                        ('__Secure-refresh', arcane, '/api/auth', True, True, 'Strict'),
                    }
                    if metadata != expected_metadata:
                        raise RuntimeError('owned browser cookie metadata assertion failed')

                    same_host = _closed_json(page.goto(
                        f'https://{arcane}:{second.server_port}/api/auth/fixture', wait_until='load'))
                    distinct_host = _closed_json(page.goto(
                        f'https://{homarr}:{second.server_port}/api/auth/fixture', wait_until='load'))
                    if same_host != {
                            'expected_cookie_set_received': True,
                            'wrong_backend_cookie_absent': False,
                    } or distinct_host != {
                            'expected_cookie_set_received': False,
                            'wrong_backend_cookie_absent': True,
                    }:
                        raise RuntimeError('owned browser cookie boundary assertion failed')
                finally:
                    browser.close()
        return {
            'schema_version': 2,
            'same_host_port_leak_demonstrated': True,
            'distinct_host_isolation_demonstrated': True,
            'same_ip_mapping_used': True,
            'wrong_backend_cookie_absent': True,
            'ca_verification': 'normal-browser-nss',
            'cookie_names': list(COOKIE_NAMES),
            'cookie_attributes': list(COOKIE_ATTRIBUTES),
        }
    finally:
        if previous_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = previous_home



def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--authorize-owned-browser-fixture', action='store_true')
    parser.add_argument('--ca', required=True, type=Path)
    parser.add_argument('--cert', required=True, type=Path)
    parser.add_argument('--key', required=True, type=Path)
    parser.add_argument('--evidence', type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.authorize_owned_browser_fixture:
        parser.error('explicit owned-browser-fixture authorization required')
    if args.evidence.exists() or not all(item.is_file() for item in (args.ca, args.cert, args.key)):
        parser.error('new evidence directory and owned TLS files required')
    args.evidence.mkdir(mode=0o700)
    try:
        result = run(args.ca.absolute(), args.cert.absolute(), args.key.absolute(),
                     args.evidence / 'browser-home')
        if set(result) != set(EVIDENCE_FIELDS):
            raise RuntimeError('owned browser cookie evidence closure failed')
        (args.evidence / 'cookie-scope.json').write_text(
            json.dumps(result, sort_keys=True) + '\n')
    except BaseException:
        # Keep private browser state for inspection, but never publish partial proof.
        raise
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
