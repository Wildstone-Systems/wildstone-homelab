"""Actual installer JS entrypoints, fake DOM/HTTP only; no browser or sockets."""
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]


class PrivateAccessUITests(unittest.TestCase):
    def render(self, access):
        result = {'result': 'complete', 'handoff': {'private_access': access, 'url_status': 'unverified'}}
        script = r'''
const fs = require('fs'), vm = require('vm');
const elements = {};
const element = id => elements[id] ||= {innerHTML: '', addEventListener(name, action) {this[name] = action;}};
global.document = {getElementById: element};
global.window = {};
global.localStorage = {getItem() {return null;}, setItem() {}};
global.crypto = {randomUUID() {return '12345678-1234-4123-8123-123456789012';}};
global.fetch = async () => ({ok: true, text: async () => process.argv[1]});
vm.runInThisContext(fs.readFileSync('catalog/web/install.js', 'utf8'));
window.catalogInstall.init({designated_host: 'host_fixture'});
window.catalogInstall.mount({id: 'audiobookshelf', install_enabled: true, bindings: [], application_origin: 'https://audiobooks.example.invalid'});
(async () => {await element('fresh-status').click(); console.log(element('installation').innerHTML);})();
'''
        completed = subprocess.run(['node', '-e', script, json.dumps(result)], cwd=ROOT,
                                   capture_output=True, text=True, timeout=10, check=True)
        return completed.stdout

    def test_available_access_has_operator_instructions_not_a_qualified_url(self):
        html = self.render({'status': 'available', 'local_url': 'http://127.0.0.1:18765',
            'tunnel_command': 'ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:172.30.0.5:80 SSH_USER@SSH_HOST',
            'operator_handoff_usable': False, 'ssh_forward_status': 'unverified'})
        for text in ('Operator-started private first-run access', 'authorized SSH login',
                     'host-key', 'foreground', 'Ctrl-C', 'port conflict', 'Fetch fresh status',
                     'software path passed isolated qualification',
                     'actual client SSH connection remains unverified', 'per-client observations',
                     'ssh_forward_status', 'operator_handoff_usable',
                     'authorized forwarding', 'do not change server policy',
                     'No public ingress or host port'):
            self.assertIn(text, html)
        self.assertNotIn('not yet qualified', html)
        self.assertIn('SSH_USER@SSH_HOST</code>', html)
        self.assertIn('http://127.0.0.1:18765</code>', html)
        self.assertNotIn('Configure and verify private access manually before', html)

    def test_docs_separate_isolated_qualification_from_client_and_release_readiness(self):
        for relative in ('catalog/INSTALLATION.md', 'catalog/web/README.md'):
            with self.subTest(path=relative):
                text = (ROOT / relative).read_text()
                for required in (
                    'https://github.com/Wildstone-Systems/wildstone-homelab/actions/runs/50745779997',
                    'eff3c064da110d3dd85e47a9b895d013cea4d919',
                    'software path passed isolated qualification', 'per-client observations',
                    'actual client SSH connection remains unverified',
                    'Full required CI', 'recreation/rediscovery', 'reliability',
                    'not whole-product release clearance', 'do not change server policy'):
                    self.assertIn(required, text)
                self.assertNotIn('real SSH-forward user path is **not yet qualified**', text)

    def test_unavailable_access_has_no_tunnel_or_replay_instruction(self):
        html = self.render({'status': 'unavailable', 'operator_handoff_usable': False})
        self.assertIn('Private access unavailable', html)
        self.assertIn('Do not reinstall or replay', html)
        self.assertNotIn('ssh -N', html)
        self.assertNotIn('SSH_USER@SSH_HOST', html)

    def test_access_text_is_escaped(self):
        html = self.render({'status': 'available', 'tunnel_command': '<script>bad()</script>',
                            'local_url': '<img src=x onerror=bad()>'})
        self.assertNotIn('<script>bad()', html)
        self.assertNotIn('<img src=x', html)
        self.assertIn('&lt;script&gt;', html)
