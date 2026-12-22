"""Read-only UI tests; local sockets and disposable files only, no runtime tools."""
import importlib
import json
from pathlib import Path
import unittest


class CatalogDataTests(unittest.TestCase):
    def test_bundled_authority_and_unknown_observations(self):
        web = importlib.import_module('catalog.web_server')
        data = web.catalog_document()
        self.assertEqual(data['schema_version'], 1)
        self.assertEqual(len(data['apps']), 6)
        by_id = {app['id']: app for app in data['apps']}
        self.assertEqual(set(by_id), {'immich', 'audiobookshelf', 'jellyfin', 'seerr', 'home-assistant', 'navidrome'})
        self.assertTrue(by_id['audiobookshelf']['bundled'])
        self.assertEqual(by_id['audiobookshelf']['catalog_revision'], '3')
        self.assertEqual(len(by_id['audiobookshelf']['bindings']), 6)
        for app in data['apps']:
            self.assertFalse(app['install_enabled'])
            self.assertTrue(app['disabled_reason'])
            self.assertEqual(app['installed'], 'unknown')
            self.assertEqual(app['runtime'], 'unknown')
            if app['id'] != 'audiobookshelf':
                self.assertFalse(app['bundled'])
                self.assertIsNone(app['catalog_revision'])
                self.assertEqual(app['bindings'], [])
        self.assertNotIn('secret_references', json.dumps(data))


    def test_selected_catalog_controls_membership_and_revision(self):
        import tempfile
        web = importlib.import_module('catalog.web_server')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'catalog.json'
            path.write_text(json.dumps({'schema_version': 1, 'catalog_id': 'test-catalog', 'catalog_version': '7', 'projects': []}))
            data = web.catalog_document(path)
            self.assertEqual(data['catalog_version'], '7')
            self.assertTrue(all(not app['bundled'] for app in data['apps']))
            self.assertTrue(all(app['catalog_revision'] is None for app in data['apps']))
            self.assertTrue(all(not app['bindings'] for app in data['apps']))
            self.assertTrue(all(app['disabled_reason'] == app['pending_reason'] for app in data['apps']))

    def test_invalid_catalog_refuses_before_socket(self):
        import tempfile
        from unittest.mock import patch
        web = importlib.import_module('catalog.web_server')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'catalog.json'
            path.write_text('{}')
            with patch.object(web, 'ThreadingHTTPServer') as server:
                with self.assertRaises(ValueError):
                    web.create_server(port=0, catalog_path=path)
                server.assert_not_called()

    def test_bundled_pending_reason_is_not_false(self):
        web = importlib.import_module('catalog.web_server')
        app = next(app for app in web.catalog_document()['apps'] if app['id'] == 'audiobookshelf')
        self.assertIsNone(app['pending_reason'])


class TransportTests(unittest.TestCase):
    def setUp(self):
        import threading
        self.web = importlib.import_module('catalog.web_server')
        self.server = self.web.create_server(port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, path, method='GET', headers=None):
        import http.client
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return result

    def test_public_assets_and_dto(self):
        for path, content_type in [('/', 'text/html'), ('/app.js', 'text/javascript'), ('/install.js', 'text/javascript'), ('/style.css', 'text/css'), ('/api/catalog', 'application/json')]:
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertTrue(headers['Content-Type'].startswith(content_type))
                self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
                self.assertEqual(headers['Cache-Control'], 'no-store')
                self.assertNotIn('Access-Control-Allow-Origin', headers)
                self.assertTrue(body)
        self.assertEqual(len(json.loads(self.request('/api/catalog')[2])['apps']), 6)
        self.assertIn(b'<dialog', self.request('/')[2])
        self.assertIn(b'disabled', self.request('/app.js')[2])

    def test_closed_paths_methods_and_origins(self):
        for path in ['/api/catalog?path=/etc/passwd', '/api/catalog?catalog_path=other', '/candidates.json', '/../web_server.py', '/%2e%2e/web_server.py', '/api/install', '/favicon.ico']:
            self.assertEqual(self.request(path)[0], 404, path)
        for method in ['POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS', 'HEAD']:
            self.assertEqual(self.request('/api/catalog', method)[0], 405, method)
        self.assertEqual(self.request('/api/catalog', headers={'Host': 'outside.invalid'})[0], 403)
        self.assertEqual(self.request('/api/catalog', headers={'Origin': 'https://outside.invalid'})[0], 403)
        self.assertEqual(self.request('/api/catalog', headers={'Sec-Fetch-Site': 'cross-site'})[0], 403)
        self.assertEqual(self.request('/api/catalog', headers={'Origin': f'http://127.0.0.1:{self.port}'})[0], 200)

    def test_refuses_remote_bind(self):
        for host in ['0.0.0.0', '192.0.2.1', 'localhost', '::']:
            with self.assertRaises(ValueError):
                self.web.create_server(host=host, port=0)


if __name__ == '__main__':
    unittest.main()
