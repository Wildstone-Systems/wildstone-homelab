"""Owned-loopback TLS/DOM reproduction; no actual app or Docker proof."""
import argparse, http.server, json, os, ssl, subprocess, sys, threading
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--legacy', action='store_true')
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--certutil', default='certutil')
    args = parser.parse_args()
    from importlib.metadata import version
    assert version('playwright') == '1.66.1', 'reviewed Playwright 1.66.1 required'
    from playwright.sync_api import sync_playwright, Error
    root = args.evidence.absolute()
    root.mkdir(mode=0o700)
    os.umask(0o077)
    def command(*argv):
        subprocess.run(argv, check=True, capture_output=True, timeout=30)
    command('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
            '-subj', '/CN=Owned fixture CA', '-addext', 'basicConstraints=critical,CA:TRUE',
            '-keyout', str(root/'ca.key'), '-out', str(root/'ca.crt'))
    command('openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=127.0.0.1',
            '-keyout', str(root/'server.key'), '-out', str(root/'server.csr'))
    (root/'extensions').write_text('subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\nbasicConstraints=critical,CA:FALSE\n')
    command('openssl', 'x509', '-req', '-in', str(root/'server.csr'), '-CA', str(root/'ca.crt'),
            '-CAkey', str(root/'ca.key'), '-CAcreateserial', '-days', '1', '-extfile', str(root/'extensions'), '-out', str(root/'server.crt'))
    requests = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            requests.append((self.path, self.headers.get('Host'), self.headers.get('Cookie'), self.headers.get('Sec-Fetch-Site')))
            if self.path == '/api/auth/me':
                assert self.headers.get('Cookie') == 'helper-session=owned-fixture'
                payload = json.dumps({'data': {'username': 'fixture-operator', 'isGlobalAdmin': True}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
            else:
                # InputGroup.Input from pinned Arcane renders ordinary input,
                # initially type=password, with explicit Label for associations.
                payload = b'''<!doctype html><html><body><label for="current-password">Current Password</label><input id="current-password" type="password"><label for="new-password">New Password</label><input id="new-password" type="password"><label for="confirm-password">Confirm New Password</label><input id="confirm-password" type="password"></body></html>'''
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.send_header('Set-Cookie', 'helper-session=owned-fixture; Secure; HttpOnly; SameSite=Lax; Path=/')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(root/'server.crt'), str(root/'server.key'))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    worker = threading.Thread(target=server.serve_forever)
    os.environ['HOME'] = str(root/'browser-home')
    db = Path(os.environ['HOME'])/'.pki/nssdb'
    db.mkdir(parents=True)
    certutil = args.certutil
    command(certutil, '-N', '-d', 'sql:'+str(db), '--empty-password')
    command(certutil, '-A', '-d', 'sql:'+str(db), '-n', 'owned-helper', '-t', 'CT,C,C', '-i', str(root/'ca.crt'))
    origin = 'https://127.0.0.1:' + str(server.server_port)
    report = {}
    worker.start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context()
                page = context.new_page()
                assert page.goto(origin + '/').status == 200
                report['chromium_private_ca_navigation_verified'] = True
                report['password_role_count'] = page.get_by_role('textbox', name='Current Password', exact=True).count()
                report['password_label_count'] = page.get_by_label('Current Password', exact=True).count()
                assert report['password_label_count'] == 1
                for label, exact in (('Current Password', False), ('New Password', True), ('Confirm New Password', False)):
                    locator = page.get_by_role('textbox', name=label, exact=exact)
                    assert locator.count() == 1
                    locator.fill('fixture-only')
                    assert page.get_by_label(label, exact=True).input_value() == 'fixture-only'
                report['existing_password_role_locators_verified'] = True
                try:
                    context.request.get(origin + '/api/auth/me')
                except Error as error:
                    report['node_api_private_ca_rejected'] = ('unable to verify the first certificate' in str(error).lower()
                        or 'self-signed certificate' in str(error).lower()
                        or 'unable to get local issuer certificate' in str(error).lower())
                else:
                    report['node_api_private_ca_rejected'] = False
                assert report['node_api_private_ca_rejected']
                assert not [x for x in requests if x[0] == '/api/auth/me']
                if args.legacy:
                    report['status'] = 'RED-LEGACY-TRANSPORT'
                else:
                    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
                    from bootstrap.tests.real_ip_service_access import browser_arcane_me
                    observed = browser_arcane_me(page)
                    assert observed['status'] == 200
                    assert observed['document']['data']['username'] == 'fixture-operator'
                    reads = [x for x in requests if x[0] == '/api/auth/me']
                    assert len(reads) == 1 and reads[0][1] == origin.removeprefix('https://')
                    assert reads[0][2] == 'helper-session=owned-fixture' and reads[0][3] == 'same-origin'
                    report.update(status='GREEN-BROWSER-TRANSPORT', one_authenticated_same_origin_get=True)
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
        assert not worker.is_alive()
    report['cleanup_verified'] = True
    (root/'report.json').write_text(json.dumps(report, sort_keys=True)+'\n')
    print(json.dumps(report, sort_keys=True))
    return 1 if args.legacy else 0

if __name__ == '__main__':
    raise SystemExit(main())
