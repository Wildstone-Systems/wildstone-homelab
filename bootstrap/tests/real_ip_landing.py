"""Standalone Caddy test, no Docker/root/system changes.

Explicit --caddy user-owned binary and --evidence new scratch directory required.
Adapts canonical runtime Caddyfile, changes ONLY listeners/admin/storage/automatic
redirects for isolation. Does not qualify the real private-IP socket or app login.
Optional --browser requires Playwright+Chromium already installed by the operator.
"""
import argparse
import contextlib
import copy
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time


IP = '192.168.50.10'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def request(port, host=IP, method='GET', path='/'):
    if host is None:
        # HTTP/1.0 allows absent authority; HTTP/1.1 absence is malformed.
        with socket.create_connection(('127.0.0.1', port), timeout=3) as sock:
            sock.sendall(b'GET / HTTP/1.0\r\n\r\n')
            response = http.client.HTTPResponse(sock)
            response.begin()
            return response.status, dict(response.getheaders()), response.read()
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        connection.putrequest(method, path, skip_host=True)
        connection.putheader('Host', host)
        connection.endheaders()
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def adapt(binary, text, directory):
    directory.mkdir()
    source = directory / 'canonical.Caddyfile'
    source.write_text(text)
    result = subprocess.run([str(binary), 'adapt', '--config', str(source)],
                            capture_output=True, text=True, check=True, timeout=15)
    config = json.loads(result.stdout)
    (directory / 'canonical.json').write_text(json.dumps(config, indent=2))
    return config


@contextlib.contextmanager
def serve(binary, canonical, directory):
    profile = copy.deepcopy(canonical)
    # The production mapping remains the validated RFC1918 address TCP 80/443
    # in Compose. Never bind those here. Preserve every adapted route verbatim.
    ports = {}
    for server in profile['apps']['http']['servers'].values():
        original = server['listen'][0]
        port = free_port()
        ports[original] = port
        server['listen'] = [f'127.0.0.1:{port}']
        server.setdefault('automatic_https', {})['disable_redirects'] = True
        if original in (':80', ':8080'):
            # Preserve the canonical cleartext listener when rebasing its port;
            # otherwise Caddy sees a non-HTTP port plus an IP Host and enables TLS.
            server['automatic_https']['disable'] = True
        server['protocols'] = ['h1', 'h2']
    profile['admin'] = {'disabled': True, 'config': {'persist': False}}
    profile['storage'] = {'module': 'file_system', 'root': str(directory / 'storage')}
    target = directory / 'loopback.json'
    target.write_text(json.dumps(profile, indent=2))
    environment = {**os.environ, 'HOME': str(directory),
                   'XDG_DATA_HOME': str(directory / 'data'),
                   'XDG_CONFIG_HOME': str(directory / 'config')}
    with (directory / 'caddy.log').open('w') as log:
        process = subprocess.Popen([str(binary), 'run', '--config', str(target)],
                                   env=environment, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError('Caddy exited; inspect scratch caddy.log')
                try:
                    request(ports[':80'])
                    break
                except OSError:
                    time.sleep(.05)
            else:
                raise RuntimeError('Caddy listener did not become available')
            yield ports
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def default_deny_baseline(caddyfile, ingress):
    """Remove the numeric launchpad while preserving the generic deny site."""
    start_marker = f'http://{ingress} {{\n'
    deny_marker = '\n\nhttp:// {\n\trespond 404\n}'
    start = caddyfile.index(start_marker)
    end = caddyfile.index(deny_marker, start)
    return caddyfile[:start] + caddyfile[end + 2:]


def expected_landing_links(manifest):
    hosts = {route.name: route.host for route in manifest.routes}
    return {
        f"https://{hosts['homarr']}/",
        f"https://{hosts['arcane']}/",
        '/wildstone-local-root.crt',
    }


def browser_check(port, directory, manifest):
    from playwright.sync_api import sync_playwright
    results = []
    with sync_playwright() as playwright:
        # Test-only HTTP forward transport straight to Caddy's owned loopback
        # socket. Caddy receives the actual numeric URL authority; it does not
        # proxy to another app. No resolver/route/hosts-file changes are needed.
        browser = playwright.chromium.launch(
            headless=True, proxy={'server': f'http://127.0.0.1:{port}'})
        try:
            for name, width, height in [('desktop', 1440, 1000), ('mobile', 390, 844)]:
                page = browser.new_page(viewport={'width': width, 'height': height})
                requests, failures = [], []
                page.on('request', lambda req: requests.append(req.url))
                page.on('pageerror', lambda error: failures.append(str(error)))
                response = page.goto(f'http://{IP}/', wait_until='networkidle')
                assert response.status == 200
                assert page.url == f'http://{IP}/'
                assert page.title() == 'Wildstone · Your private homelab'
                assert page.get_by_role('heading', name='Your homelab starts here.').is_visible()
                assert page.locator('article').count() == 3
                assert page.locator('script, form, input').count() == 0
                assert page.locator('a').count() == 3
                links = set(page.locator('a').evaluate_all(
                    '(items) => items.map((item) => item.getAttribute("href"))'))
                assert links == expected_landing_links(manifest), links
                assert page.locator('body').evaluate('(e) => e.scrollWidth <= window.innerWidth')
                assert not failures, failures
                assert requests == [f'http://{IP}/'], requests
                page.screenshot(path=str(directory / (name + '.png')), full_page=True)
                results.append({'viewport': name, 'width': width, 'status': response.status,
                                'url': page.url, 'no_overflow': True, 'requests': requests})
                page.close()
        finally:
            browser.close()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--caddy', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--source-root', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--browser', action='store_true')
    args = parser.parse_args()
    binary, evidence = args.caddy.resolve(), args.evidence.resolve()
    evidence.mkdir(exist_ok=False)
    sys.path.insert(0, str(args.source_root.resolve()))
    from bootstrap import foundation as f
    settings = f.Settings(Path('/opt/wildstone-fixture'), IP, '10.71.0.0/24', 10001, 10001)
    text = next(v.decode() for p, v in f._configuration(settings).items() if p.name == 'Caddyfile')
    # Remove the numeric launchpad and prove the generic default-deny site on
    # real Caddy before serving the new canonical configuration.
    before = default_deny_baseline(text, IP)
    old = adapt(binary, before, evidence / 'before')
    new = adapt(binary, text, evidence / 'after')
    for name, server in old['apps']['http']['servers'].items():
        if server['listen'] != [':80']:
            assert server == new['apps']['http']['servers'][name]
    with serve(binary, old, evidence / 'before') as ports:
        assert request(ports[':80'])[0] == 404
    checks = []
    with serve(binary, new, evidence / 'after') as ports:
        status, headers, body = request(ports[':80'])
        assert status == 200 and 'Location' not in headers
        assert headers['Content-Type'] == 'text/html; charset=utf-8'
        assert headers['Cache-Control'] == 'no-store'
        assert body.decode() == f.routes.render_landing_page(
            IP, manifest=f._route_manifest(), native=True)
        (evidence / 'served.html').write_bytes(body)
        checks.append({'host': IP, 'method': 'GET', 'status': status})
        for host in ('unknown.invalid', '192.168.50.11', '8.8.8.8', '127.0.0.1',
                     IP + '.evil.invalid', IP + '.', None):
            result = request(ports[':80'], host)
            assert result[0] == 404, (host, result[0])
            checks.append({'host': host, 'status': result[0]})
        # Caddy matches the normalized root, not a literal raw request target.
        # Accept its normal aliases without granting file or application access.
        aliases = ('//', '/./', '/a/../', '/%2e/', '/%2f')
        for path in ('/', *aliases):
            result = request(ports[':80'], path=path)
            assert result[0] == 200 and result[2] == body, (path, result[0])
            assert 'Location' not in result[1]
            assert request(ports[':80'], method='HEAD', path=path)[0::2] == (200, b'')
            checks.append({'host': IP, 'path': path, 'method': 'GET',
                           'status': result[0], 'same_static_body': True})
            for method in ('POST', 'PUT'):
                assert request(ports[':80'], method=method, path=path)[0] == 404
            for host in ('unknown.invalid', '192.168.50.11', '8.8.8.8',
                         IP + '.evil.invalid'):
                assert request(ports[':80'], host=host, path=path)[0] == 404
        for path in ('/admin', '/foo', '/foo/bar', '/../admin', '/healthz',
                     '/../../etc/passwd'):
            result = request(ports[':80'], path=path)
            assert result[0] == 404, (path, result[0])
            checks.append({'host': IP, 'path': path, 'method': 'GET', 'status': result[0]})
        assert request(ports[':8080'], '127.0.0.1', path='/healthz')[0] == 200
        assert request(ports[':8080'], '127.0.0.1')[0] == 404
        browsers = browser_check(ports[':80'], evidence, f._route_manifest()) if args.browser else []
    report = {'runtime_source': str(Path(f.__file__).resolve()),
              'caddy_version': subprocess.check_output([str(binary), 'version'], text=True).strip(),
              'canonical_sha256': hashlib.sha256(text.encode()).hexdigest(),
              'baseline_ip_status': 404, 'checks': checks, 'head_status': 200,
              'health_status': 200, 'hostname_tls_and_health_config_unchanged': True,
              'browsers': browsers, 'cleanup': 'owned Caddy processes stopped',
              'boundary': 'loopback-only listener override; actual LAN bind and native apps not qualified'}
    (evidence / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
