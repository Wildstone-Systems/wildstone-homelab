"""Opt-in GitHub-hosted disposable real-app experiment, not installer acceptance.

Never invoke against a user machine, shared daemon or self-hosted runner. The
workflow runs this driver with production imports from an extracted exact-commit
archive. No captured passwords, traces, network bodies or app logs are exported.
"""
import os
from contextlib import contextmanager
from urllib.parse import urlsplit


def browser_request_allowed(ingress, origins, method, url):
    parsed = urlsplit(url)
    if parsed.scheme == 'https' and parsed.netloc in {
            urlsplit(origin).netloc for origin in origins.values()}:
        return True
    return (parsed.scheme == 'http' and parsed.netloc == ingress and method in ('GET', 'HEAD')
            and parsed.path in ('/', '/wildstone-local-root.crt', '/favicon.ico'))


def authorize_hosted_fixture(environment, confirmed):
    if (not confirmed or environment.get('GITHUB_ACTIONS') != 'true'
            or environment.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise ValueError('explicit disposable GitHub-hosted fixture authorization required')


def failure_details(error):
    """Closed hints only: never stringify exceptions or export their payloads."""
    import re
    cls = type(error)
    if cls.__module__ == 'playwright._impl._errors' and cls.__name__ in ('Error', 'TimeoutError', 'TargetClosedError'):
        kind = {'Error': 'playwright-error', 'TimeoutError': 'timeout', 'TargetClosedError': 'target-closed'}[cls.__name__]
    else:
        kind = next((name for category, name in (
            (AssertionError, 'assertion'), (TimeoutError, 'timeout'),
            (ValueError, 'value-error'), (OSError, 'os-error'))
            if isinstance(error, category)), 'other')
    tokens = (
        ('ERR_CERT_AUTHORITY_INVALID', 'certificate-authority'),
        ('ERR_CERT_COMMON_NAME_INVALID', 'certificate-name'),
        ('ERR_CONNECTION_REFUSED', 'connection-refused'),
        ('ERR_CONNECTION_RESET', 'connection-reset'),
        ('ERR_CONNECTION_CLOSED', 'connection-closed'),
        ('ERR_NAME_NOT_RESOLVED', 'name-resolution'),
        ('ERR_SSL_PROTOCOL_ERROR', 'tls-protocol'),
        ('ERR_TIMED_OUT', 'transport-timeout'),
        ('ERR_ABORTED', 'navigation-aborted'),
    )
    current, seen = error, set()
    for _ in range(4):
        if not isinstance(current, BaseException) or id(current) in seen:
            break
        seen.add(id(current))
        args = BaseException.args.__get__(current)
        message = args[0][:4096] if args and type(args[0]) is str else ''
        for token, category in tokens:
            if re.search(r'(?<![A-Z0-9_])' + token + r'(?![A-Z0-9_])', message):
                return {'exception_kind': kind, 'transport_error': category}
        cause = BaseException.__cause__.__get__(current)
        current = cause if cause is not None else BaseException.__context__.__get__(current)
    return {'exception_kind': kind, 'transport_error': 'not-classified'}


def homarr_transition_endpoint(ingress, method, url):
    """Classify only pinned Welcome POST paths; never retain their URLs."""
    if method != 'POST' or not isinstance(url, str) or len(url) > 4096:
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != 'https' or parsed.netloc != ingress:
        return None
    if parsed.path == '/api/onboarding/claim':
        return 'bootstrapclaim'
    if parsed.path.startswith('/api/trpc/') and 'onboard.nextStep' in parsed.path[len('/api/trpc/'):].split(','):
        return 'onboard-nextstep'
    if parsed.path == '/init':
        # Locale prefix is "never"; Welcome's onSuccess calls the Next server
        # action at this current route. Status alone does not prove its effect.
        return 'revalidate-init'
    return None


@contextmanager
def observe_homarr_welcome(page, ingress, destination):
    """One passive, bounded observation of the existing click->admin wait only."""
    facts = {'responses': [], 'responses_truncated': False, 'observer_error': False,
             'ui_captured': False, 'ui': {'welcome_visible': False,
                 'known_alert_visible': False, 'start_button_disabled': False}}
    def received(response):
        try:
            kind = homarr_transition_endpoint(ingress, response.request.method, response.url)
            if kind is None:
                return
            status = response.status
            if type(status) is not int or not 100 <= status <= 599:
                facts['observer_error'] = True
                return
            if len(facts['responses']) == 8:
                facts['responses_truncated'] = True
            else:
                facts['responses'].append({'endpoint_kind': kind, 'status': status})
        except Exception:
            facts['observer_error'] = True
    registered = False
    failed = False
    try:
        page.on('response', received)
        registered = True
    except Exception:
        facts['observer_error'] = True
    try:
        yield facts
    except Exception:
        failed = True
        try:
            ui = page.evaluate("""() => {
                const title = document.querySelector('#onboarding-welcome-title');
                const hero = title?.closest('section');
                const visible = el => Boolean(el && el.getClientRects().length &&
                    getComputedStyle(el).visibility !== 'hidden');
                const button = Array.from(hero?.querySelectorAll('button') ?? [])
                    .find(el => el.textContent.trim() === 'Get started');
                return {welcome_visible: visible(title),
                    known_alert_visible: Array.from(document.querySelectorAll('[role=alert]')).some(visible),
                    start_button_disabled: Boolean(button?.disabled)};
            }""")
            if (type(ui) is not dict or set(ui) != set(facts['ui'])
                    or not all(type(value) is bool for value in ui.values())):
                raise ValueError('invalid fixed UI snapshot')
            facts['ui'] = ui
            facts['ui_captured'] = True
        except Exception:
            facts['observer_error'] = True
        raise
    finally:
        if registered:
            try:
                page.remove_listener('response', received)
            except Exception:
                facts['observer_error'] = True
        if failed and destination is not None:
            destination.update(facts)


def browser_arcane_me(page):
    """One public GET in Chromium's verified origin/cookie/TLS context.

    APIRequestContext is Node HTTPS, not the browser's NSS trust store. Keep the
    prior APIRequestContext default 30-second request cap, including body read.
    """
    return page.evaluate("""async () => {
        const response = await fetch('/api/auth/me', {
            method: 'GET', credentials: 'same-origin', redirect: 'error',
            signal: AbortSignal.timeout(30000)
        });
        return {status: response.status, document: await response.json()};
    }""")


def exercise_browser(foundation, settings, runtime, root, progress, browser_step=lambda value: None, transition_diagnostics=None):
    """Pinned upstream native UI actions; fixture users only, no API auth bypass."""
    import secrets
    from pathlib import Path
    from playwright.sync_api import sync_playwright, Error
    origins = foundation.service_origins(settings)
    home = origins['homarr']
    arcane = origins['arcane']
    launchpad = 'http://' + settings.ingress + '/'
    # Chromium on Linux uses this private HOME's NSS database for local anchors.
    os.environ['HOME'] = str(root / 'browser-home')
    Path(os.environ['HOME']).mkdir(mode=0o700)
    with sync_playwright() as playwright:
        host_rules = ','.join('MAP ' + urlsplit(origin).hostname + ' ' + settings.ingress
                              for origin in origins.values())
        progress('untrusted-browser')
        browser = playwright.chromium.launch(
            headless=True, args=['--host-resolver-rules=' + host_rules])
        try:
            page = browser.new_page()
            try:
                page.goto(home + '/', timeout=30000)
            except Error as error:
                if 'ERR_CERT_AUTHORITY_INVALID' not in str(error):
                    raise ValueError('unexpected untrusted browser failure') from None
            else:
                raise ValueError('browser unexpectedly trusted fixture CA before import')
        finally:
            browser.close()
        trust = foundation._layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
        database = Path(os.environ['HOME']) / '.pki/nssdb'
        database.mkdir(parents=True)
        runtime.run(('certutil', '-N', '-d', 'sql:' + str(database), '--empty-password'))
        runtime.run(('certutil', '-A', '-d', 'sql:' + str(database), '-n', 'wildstone-owned-fixture',
                     '-t', 'CT,C,C', '-i', str(trust)))
        progress('trusted-browser-launchpad')
        browser = playwright.chromium.launch(
            headless=True, args=['--host-resolver-rules=' + host_rules])
        try:
            context = browser.new_context(viewport={'width': 1440, 'height': 1000}, locale='en-US')
            blocked_navigation = []
            def route_request(route):
                req = route.request
                if browser_request_allowed(settings.ingress, origins, req.method, req.url):
                    route.continue_()
                else:
                    if req.is_navigation_request():
                        blocked_navigation.append(True)
                    route.abort()
            context.route('**/*', route_request)
            page = context.new_page()
            page.set_default_timeout(60000)
            response = page.goto(launchpad)
            assert response.status == 200
            assert page.get_by_role('link', name='Open Homarr').get_attribute('href') == home + '/'
            assert page.get_by_role('link', name='Open Arcane').get_attribute('href') == arcane + '/'
            assert page.locator('form, input').count() == 0
            progress('homarr-native-owner')
            browser_step('homarr-open-link')
            page.get_by_role('link', name='Open Homarr').click()
            browser_step('homarr-welcome')
            page.get_by_role('heading', name='Welcome home.').wait_for()
            browser_step('homarr-origin')
            assert urlsplit(page.url).netloc == urlsplit(home).netloc
            with observe_homarr_welcome(page, urlsplit(home).netloc, transition_diagnostics):
                browser_step('homarr-get-started')
                page.get_by_role('button', name='Get started').click()
                browser_step('homarr-admin-form')
                page.get_by_role('heading', name='Create your administrator').wait_for()
            password = secrets.token_urlsafe(32) + 'Aa1!'
            browser_step('homarr-admin-username')
            page.get_by_label('Administrator username').fill('fixture-owner')
            browser_step('homarr-admin-password')
            page.get_by_label('Password', exact=True).fill(password)
            browser_step('homarr-admin-confirm')
            page.get_by_label('Confirm password').fill(password)
            browser_step('homarr-admin-submit')
            page.locator('button[type=submit]').click()
            browser_step('homarr-defaults')
            page.get_by_role('heading', name='Start with familiar defaults').wait_for()
            browser_step('homarr-review')
            page.get_by_role('button', name='Review (6/6)').click()
            browser_step('homarr-build')
            page.get_by_role('button', name='Build my board').click()
            browser_step('homarr-finish')
            page.get_by_role('heading', name='Your first board is ready.').wait_for()
            browser_step('homarr-open-board')
            page.get_by_role('link', name='Open my board').click()
            browser_step('homarr-board')
            page.locator('[data-testid="board-canvas"][data-board-hydrated="true"]').wait_for()
            progress('homarr-native-login')
            context.clear_cookies()
            page.goto(home + '/auth/login?callbackUrl=/boards/dashboard')
            page.get_by_label('Username').fill('fixture-owner')
            page.locator('#password').fill(password)
            page.locator('button[type=submit]').click()
            page.wait_for_url(home + '/boards/dashboard')
            page.locator('[data-testid="board-canvas"][data-board-hydrated="true"]').wait_for()
            homarr_sessions = [c for c in context.cookies() if c['name'] == 'homarr.session-token']
            assert homarr_sessions and all(c['secure'] and c['httpOnly'] and c['sameSite'] == 'Lax' for c in homarr_sessions)
            page.reload()
            page.locator('[data-testid="board-canvas"][data-board-hydrated="true"]').wait_for()
            progress('arcane-native-login')
            browser_step('arcane-launchpad')
            page.goto(launchpad)
            browser_step('arcane-open-link')
            page.get_by_role('link', name='Open Arcane').click()
            browser_step('arcane-username')
            page.get_by_label('Username').fill('wildstone-operator')
            browser_step('arcane-initial-password')
            native_password = (settings.root / 'srv/wildstone/platform/arcane/data/initial-admin-password').read_text().strip()
            browser_step('arcane-password')
            page.get_by_label('Password', exact=True).fill(native_password)
            browser_step('arcane-submit')
            page.get_by_role('button', name='Sign in to Arcane', exact=True).click()
            browser_step('arcane-dashboard')
            page.wait_for_url(arcane + '/dashboard')
            browser_step('arcane-password-dialog')
            dialog = page.get_by_role('dialog', name='Change Default Password')
            dialog.wait_for()
            browser_step('arcane-current-password')
            dialog.get_by_role('textbox', name='Current Password').fill(native_password)
            browser_step('arcane-new-password')
            dialog.get_by_role('textbox', name='New Password', exact=True).fill(password)
            browser_step('arcane-confirm-password')
            dialog.get_by_role('textbox', name='Confirm New Password').fill(password)
            browser_step('arcane-change-submit')
            dialog.get_by_role('button', name='Change Password', exact=True).click()
            browser_step('arcane-change-dismissed')
            dialog.wait_for(state='hidden')
            browser_step('arcane-me')
            response = browser_arcane_me(page)
            browser_step('arcane-me-status')
            assert response['status'] == 200
            browser_step('arcane-me-identity')
            me = response['document']['data']
            assert me['username'] == 'wildstone-operator' and me['isGlobalAdmin'] is True
            browser_step('arcane-me-change-complete')
            assert me['requiresPasswordChange'] is False
            browser_step('arcane-session')
            sessions = [c for c in context.cookies() if c['name'] == '__Host-token' or c['name'].startswith('__Host-token.')]
            assert sessions and all(c['secure'] and c['httpOnly'] and c['sameSite'] == 'Lax' for c in sessions)
            browser_step('arcane-reload')
            page.reload()
            browser_step('arcane-final-navigation')
            page.wait_for_url(arcane + '/dashboard')
            browser_step('arcane-boundary')
            assert not blocked_navigation
            # Deliberately no screenshots, HAR, tracing or raw response export.
            return {'browser_ca_import_verified': True, 'untrusted_browser_refused': True,
                    'launch_links_exercised': True, 'homarr_native_owner_and_login': True,
                    'arcane_native_login_and_password_change': True, 'secure_session_cookies': True}
        finally:
            browser.close()


def main(argv=None):
    import argparse
    import hashlib
    import ipaddress
    import json
    from pathlib import Path
    import re
    import socket
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--confirm-disposable-runner', action='store_true')
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args(argv)
    # This guard is intentionally before imports of production adapters or writes.
    try:
        authorize_hosted_fixture(os.environ, args.confirm_disposable_runner)
    except ValueError:
        return 2
    from bootstrap import foundation, network_discovery
    runtime = foundation.Runtime()
    stage = 'fixture-preflight'
    report = {'status': 'FAIL', 'scope': 'development-real-app-experiment',
              'cleanup_verified': False, 'owner_client_verified': False, 'required_ci': False}
    projects = []
    network_created = False
    last_browser_step = 'not-started'
    transition_diagnostics = {}
    def progress(value):
        nonlocal stage, last_browser_step
        stage = value
        last_browser_step = 'not-started'
    def browser_step(value):
        nonlocal last_browser_step
        last_browser_step = value
    try:
        if (os.geteuid() != 0 or args.root.exists() or Path('/srv/wildstone').exists()
                or not args.root.is_absolute() or args.root.is_symlink()
                or runtime.run(('docker', 'ps', '-aq')).strip()
                or runtime.run(('docker', 'network', 'ls', '--filter', 'name=^wildstone-routing$', '--format', '{{.ID}}')).strip()):
            raise ValueError('disposable fixture requires clean runner')
        # No DNS, route, hosts-file, forwarding or network configuration changes;
        # Chromium receives only an explicit test-process host mapping.
        snapshot = network_discovery.inspect()
        settings = network_discovery.select(snapshot)
        from dataclasses import replace
        settings = replace(settings, root=args.root, uid=0, gid=0)
        for port in (80, 443):
            with socket.socket() as sock:
                sock.bind((settings.ingress, port))
        progress('fixture-files')
        args.root.mkdir(mode=0o700)
        # Arcane's source-owned read-only project mount is fixed absolute.
        # This path is created only after the clean hosted-runner guard above.
        Path('/srv/wildstone/config/projects').mkdir(parents=True)
        config = foundation._configuration(settings)
        for path, content in config.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            path.chmod(0o644 if path.name == 'Caddyfile' else 0o600)
        for path in foundation.plan(settings)['state_paths']:
            Path(path).mkdir(parents=True, exist_ok=True)
        # Explicit disposable fixture startup secrets, not application-user APIs.
        import secrets
        for relative in foundation.SECRET_PATHS:
            path = foundation._layout(settings).runtime / 'current' / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(secrets.token_hex(32))
            path.chmod(0o600)
        progress('pinned-image-acquisition')
        for project in ('caddy', 'homarr', 'arcane'):
            image = re.search(r'^    image: (\S+)$', (foundation.SOURCE / 'platform' / project / 'compose.yaml').read_text(), re.M).group(1)
            runtime.run(('docker', 'pull', '--platform', 'linux/amd64', image), timeout=360)
            observed = json.loads(runtime.run(('docker', 'image', 'inspect', image)))
            if len(observed) != 1 or not any(d.endswith('@' + image.split('@')[1]) for d in observed[0]['RepoDigests']):
                raise ValueError('pinned image readback failed')
        progress('canonical-services')
        runtime.ensure_network(settings)
        network_created = True
        for project in ('caddy', 'homarr', 'arcane'):
            projects.append(project)
            runtime.start_service(settings, project, project)
            if project == 'caddy':
                runtime.export_root(settings)
        runtime.probe_homarr(settings)
        runtime.probe_arcane_handoff(settings)
        runtime.probe_launchpad(settings)
        report.update(exercise_browser(foundation, settings, runtime, args.root, progress, browser_step, transition_diagnostics))
        report['runtime_source_sha256'] = hashlib.sha256(Path(foundation.__file__).read_bytes()).hexdigest()
        report['ca_certificate_sha256'] = foundation.public_ca_fingerprint(settings)
        report['status'] = 'PASS'
    except Exception as error:
        # Third-party failures can contain URLs, bodies and credentials. Only the
        # closed state/class/token categories escape, never raw exception text.
        report.update({'browser_step': last_browser_step, **failure_details(error)})
        if transition_diagnostics:
            report['homarr_transition'] = transition_diagnostics
        report['status'] = 'FAIL'
    finally:
        report['stage'] = stage
        try:
            for project in reversed(projects):
                runtime.compose(settings, project, 'down', '--timeout', '20')
            if network_created:
                runtime.run(('docker', 'network', 'rm', 'wildstone-routing'))
            report['cleanup_verified'] = not runtime.run(('docker', 'ps', '-aq')).strip() and not runtime.run(
                ('docker', 'network', 'ls', '--filter', 'name=^wildstone-routing$', '--format', '{{.ID}}')).strip()
        except Exception:
            report['cleanup_verified'] = False
        if not report['cleanup_verified']:
            report['status'] = 'FAIL'
        args.report.write_text(json.dumps(report, sort_keys=True) + '\n')
        # Only closed nonsecret evidence is public; the hosted upload step runs
        # as the ordinary runner user, not this root-owned fixture process.
        args.report.chmod(0o644)
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
