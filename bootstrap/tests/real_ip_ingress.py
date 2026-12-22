"""Owned-loopback real Caddy ingress regression; NOT native app qualification.

Use an explicitly supplied Caddy 2.11.9 binary and a new scratch evidence path.
Only listener/admin/storage and public-certificate root are rebased. Automatic
redirect generation is disabled for rebased listeners; the hosted real-app lane
retains canonical ports and verifies the actual HTTP launchpad is not redirected.
"""
import argparse
import copy
import http.client
import json
from pathlib import Path
import socket
import ssl
import time

from bootstrap import foundation
from bootstrap.tests.real_ip_landing import adapt, serve, request


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--caddy', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    args = parser.parse_args(argv)
    evidence = args.evidence.absolute()
    evidence.mkdir(exist_ok=False)
    settings = foundation.Settings(Path('/opt/wildstone-fixture'), '192.168.50.10',
                                   '10.71.0.0/24', 10001, 10001)
    text = next(v.decode() for p, v in foundation._configuration(settings).items() if p.name == 'Caddyfile')
    canonical = adapt(args.caddy.absolute(), text, evidence / 'adapted')
    profile = copy.deepcopy(canonical)
    public = evidence / 'public'
    public.mkdir()
    certificate = b'public-certificate-fixture-only\n'
    (public / 'wildstone-local-root.crt').write_bytes(certificate)
    for name in ('private.key', 'Caddyfile', 'routes.json'):
        (public / name).write_bytes(b'forbidden-fixture-only\n')

    def rebase(value):
        if isinstance(value, dict):
            if value.get('handler') == 'file_server':
                assert value['root'] == '/etc/caddy'
                value['root'] = str(public)
            for child in value.values():
                rebase(child)
        elif isinstance(value, list):
            for child in value:
                rebase(child)
    rebase(profile)
    negative_checks = 0
    sni_checks = []
    with serve(args.caddy.absolute(), profile, evidence / 'adapted') as ports:
        ca = evidence / 'adapted/storage/pki/authorities/local/root.crt'
        for _ in range(100):
            if ca.exists():
                break
            time.sleep(.05)
        context = ssl.create_default_context(cafile=str(ca))

        def https(port, host, server_name):
            with socket.create_connection(('127.0.0.1', ports[':' + str(port)]), timeout=5) as raw:
                with context.wrap_socket(raw, server_hostname=server_name) as secure:
                    secure.sendall(('GET / HTTP/1.1\r\nHost: ' + host + '\r\nConnection: close\r\n\r\n').encode())
                    response = http.client.HTTPResponse(secure)
                    response.begin()
                    return response.status

        # Python/OpenSSL correctly sends no SNI when server_hostname is an IP.
        # No backend is started: 502 demonstrates routing, NOT app readiness.
        for _ in range(100):
            try:
                assert https(443, settings.ingress, settings.ingress) == 502
                break
            except ssl.SSLError:
                time.sleep(.05)
        else:
            raise AssertionError('trusted no-SNI IP certificate unavailable')
        for port, host, sni, expected in (
            (443, settings.ingress, settings.ingress, 502),
            (8443, settings.ingress + ':8443', settings.ingress, 502),
            (443, 'auth.wildstone.home.arpa', settings.ingress, 421),
            (443, settings.ingress, 'auth.wildstone.home.arpa', 421),
            (8443, settings.ingress + ':8443', 'auth.wildstone.home.arpa', 421),
            (443, 'unknown.invalid', settings.ingress, 404),
            (8443, 'unknown.invalid:8443', settings.ingress, 404),
        ):
            observed = https(port, host, sni)
            assert observed == expected, (port, host, sni, observed)
            sni_checks.append({'port': port, 'host': host, 'sni': sni if sni != settings.ingress else '(absent)', 'status': observed})
        status, headers, body = request(ports[':80'])
        assert status == 200 and 'Location' not in headers
        assert body.decode() == foundation.routes.render_landing_page(settings.ingress, native=True)
        assert b'href="https://192.168.50.10/"' in body
        assert b'href="https://192.168.50.10:8443/"' in body
        assert request(ports[':80'], path='/wildstone-local-root.crt')[0::2] == (200, certificate)
        assert request(ports[':80'], method='HEAD', path='/wildstone-local-root.crt')[0::2] == (200, b'')
        for host in ('unknown.invalid', '192.168.50.11', '8.8.8.8', '192.168.50.10.evil.invalid', None):
            for path in ('/', '/wildstone-local-root.crt'):
                assert request(ports[':80'], host=host, path=path)[0] == 404
                negative_checks += 1
        for path in ('/private.key', '/Caddyfile', '/routes.json', '/data',
                     '/data/caddy/pki/authorities/local/root.key', '/wildstone-local-root.crt/private.key',
                     '/../../etc/passwd', '/%2e%2e/private.key'):
            assert request(ports[':80'], path=path)[0] == 404
            negative_checks += 1
        for method in ('POST', 'PUT', 'DELETE'):
            for path in ('/', '/wildstone-local-root.crt'):
                assert request(ports[':80'], method=method, path=path)[0] == 404
                negative_checks += 1
    report = {'status': 'PASS', 'negative_http_checks': negative_checks, 'tls_sni_checks': sni_checks,
              'launch_links': True, 'public_certificate_exact_allowlist': True,
              'cleanup': 'owned loopback Caddy stopped',
              'boundary': 'real Caddy route/TLS proof only; no native applications or client browser trust proof'}
    (evidence / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
