import requests

from odoo.tests import tagged

from odoo.addons.elaf_cloud_docs_lite.models import cloud_http, cloud_names
from odoo.addons.elaf_cloud_docs_lite.models.cloud_http import CloudError, CloudHttp

from .common import CloudCommon, FakeResponse


@tagged('post_install', '-at_install')
class TestCloudHttp(CloudCommon):

    def http(self, **kw):
        return CloudHttp('Test', secrets=lambda: ['SUPER-SECRET-TOKEN'], **kw)

    def test_network_guard(self):
        """Any real network call fails in the tests (the guard patches requests' transport)."""
        with self.assertRaises(AssertionError):
            requests.adapters.HTTPAdapter().send(requests.Request('GET', 'https://www.googleapis.com/drive/v3/about').prepare())
        # Odoo's own test guard blocks requests.Session too (two layers).
        with self.assertRaises(Exception):
            requests.get('https://www.googleapis.com/drive/v3/about', timeout=1)

    def test_retry_after_is_honoured_and_capped(self):
        self.router.queue = [FakeResponse(429, {'error': 'slow down'}, {'Retry-After': '7'}),
                             FakeResponse(429, {}, {'Retry-After': '300'}),
                             FakeResponse(200, {'ok': True})]
        body = self.http().json('GET', 'https://example.test/x')
        self.assertEqual(body, {'ok': True})
        self.assertEqual(self.sleeps, [7.0, 60.0], "Retry-After honoured, capped at 60 s")

    def test_retry_after_http_date(self):
        self.assertEqual(cloud_http.parse_retry_after('Wed, 21 Oct 2015 07:28:00 GMT', now=1445412480 - 30), 30.0)
        self.assertIsNone(cloud_http.parse_retry_after('soon'))

    def test_server_errors_give_up_after_five_tries(self):
        self.router.queue = [FakeResponse(503, {'error': {'message': 'Backend error'}})] * 5
        with self.assertRaises(CloudError) as ctx:
            self.http().request('GET', 'https://example.test/x')
        self.assertEqual(ctx.exception.kind, 'server')
        self.assertTrue(ctx.exception.transient)
        self.assertEqual(len(self.router.calls), 5)
        self.assertEqual(self.sleeps, [2, 4, 8, 16], "exponential back-off between the 5 tries")

    def test_network_errors_are_retried(self):
        self.router.queue = [requests.exceptions.ConnectionError('boom'), FakeResponse(200, {'ok': 1})]
        self.assertEqual(self.http().json('GET', 'https://example.test/x'), {'ok': 1})
        self.router.queue = [requests.exceptions.Timeout('t')] * 2
        with self.assertRaises(CloudError) as ctx:
            self.http(max_tries=2).request('GET', 'https://example.test/x')
        self.assertEqual(ctx.exception.kind, 'network')

    def test_error_mapping(self):
        cases = [
            (FakeResponse(401, {'error': {'message': 'Invalid Credentials'}}), 'auth'),
            (FakeResponse(403, {'error': {'message': 'Forbidden', 'errors': [{'reason': 'insufficientPermissions'}]}}), 'forbidden'),
            (FakeResponse(404, {'error': {'message': 'File not found'}}), 'not_found'),
            (FakeResponse(409, {'error_summary': 'path/conflict/folder/'}), 'conflict'),
            (FakeResponse(400, {'error': 'invalid_request'}), 'bad_request'),
        ]
        for response, kind in cases:
            self.router.queue = [response]
            with self.assertRaises(CloudError) as ctx:
                self.http().request('GET', 'https://example.test/x')
            self.assertEqual(ctx.exception.kind, kind, response.status_code)
            self.assertFalse(ctx.exception.transient)

    def test_google_rate_limit_403_is_transient(self):
        self.router.queue = [FakeResponse(403, {'error': {'message': 'Rate', 'errors': [{'reason': 'userRateLimitExceeded'}]}}),
                             FakeResponse(200, {'ok': 1})]
        self.assertEqual(self.http().json('GET', 'https://example.test/x'), {'ok': 1})

    def test_401_refreshes_once(self):
        calls = []

        def refresh():
            calls.append(1)
            return {'Authorization': 'Bearer NEW'}
        self.router.queue = [FakeResponse(401, {}), FakeResponse(401, {})]
        with self.assertRaises(CloudError) as ctx:
            self.http().request('GET', 'https://example.test/x', on_unauthorized=refresh)
        self.assertEqual(ctx.exception.kind, 'auth')
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.router.calls[1]['headers']['Authorization'], 'Bearer NEW')

    def test_secrets_redacted_from_errors(self):
        self.router.queue = [FakeResponse(400, {'error': {'message': 'bad token SUPER-SECRET-TOKEN access_token=abcdefghijkl'}})]
        with self.assertRaises(CloudError) as ctx:
            self.http().request('GET', 'https://example.test/x')
        self.assertNotIn('SUPER-SECRET-TOKEN', str(ctx.exception))
        self.assertNotIn('abcdefghijkl', str(ctx.exception))
        self.assertIn('***', str(ctx.exception))

    def test_s3_xml_error_message(self):
        response = FakeResponse(403, content=b'<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>')
        self.assertEqual(cloud_http.provider_message(response), 'Access Denied (AccessDenied)')


@tagged('post_install', '-at_install')
class TestCloudNames(CloudCommon):

    def test_forbidden_characters_per_provider(self):
        self.assertEqual(cloud_names.sanitize('a/b\\c', 'gdrive'), 'a_b_c')
        self.assertEqual(cloud_names.sanitize('Q4: "plan" <v2>?*|#%.pdf', 'onedrive'), 'Q4_ _plan_ _v2______.pdf')
        self.assertEqual(cloud_names.sanitize('a:b*c?.txt', 'dropbox'), 'a_b_c_.txt')
        self.assertEqual(cloud_names.sanitize('x{y}^z~.csv', 's3'), 'x_y__z_.csv')

    def test_reserved_names_and_trailing_dots(self):
        self.assertEqual(cloud_names.sanitize('CON.txt', 'onedrive'), '_CON.txt')
        self.assertEqual(cloud_names.sanitize('desktop.ini', 'dropbox'), '_desktop.ini')
        self.assertEqual(cloud_names.sanitize('  report.  ', 'onedrive'), 'report')
        self.assertEqual(cloud_names.sanitize('', 'gdrive'), 'untitled')
        self.assertEqual(cloud_names.sanitize('...', 'gdrive'), 'untitled')

    def test_length_keeps_extension_and_is_deterministic(self):
        long = 'é' * 300 + '.pdf'
        once = cloud_names.sanitize(long, 'onedrive')
        self.assertTrue(once.endswith('.pdf'))
        self.assertLessEqual(len(once.encode('utf-8')), 255)
        self.assertEqual(once, cloud_names.sanitize(long, 'onedrive'))
        self.assertLessEqual(len(cloud_names.sanitize('k' * 500, 's3').encode('utf-8')), 200)

    def test_path_and_suffixes(self):
        self.assertEqual(cloud_names.sanitize_path('Sales Orders//S0001 (12)/', 'gdrive'), ['Sales Orders', 'S0001 (12)'])
        self.assertEqual(cloud_names.suffixed('plan.pdf', 'cloud copy 2026-12-14'), 'plan (cloud copy 2026-12-14).pdf')
        self.assertEqual(cloud_names.alternative_name('plan.pdf', 42), 'plan (42).pdf')
        self.assertEqual(cloud_names.alternative_name('README', 7), 'README (7)')
