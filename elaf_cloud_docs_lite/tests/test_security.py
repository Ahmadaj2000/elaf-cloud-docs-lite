import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import HttpSavepointCase

from odoo.addons.elaf_cloud_docs_lite import uninstall_hook
from odoo.addons.elaf_cloud_docs_lite.models import cloud_http
from odoo.addons.elaf_cloud_docs_lite.models.adapters.base import b64url

from .common import CLIENT_VALUE, CloudCommon, FakeGoogle, FakeResponse, Router, guard_network

import hashlib

SECRETS = ('GOCSPX-CLIENT-SECRET-VALUE', '1//REFRESH-TOKEN-SECRET', 'ya29.ACCESS-TOKEN')


@tagged('post_install', '-at_install')
class TestCloudSecrets(CloudCommon):

    def assertNoSecret(self, payload):
        text = json.dumps(payload, default=str)
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_secrets_never_in_rpc_payloads(self):
        self.account._elaf_adapter().test()      # stores an access token too
        Account = self.env['elaf.cloud.account'].with_user(self.admin)
        names = list(Account.fields_get().keys())
        self.assertNoSecret(Account.browse(self.account.id).read(names))
        self.assertNoSecret(Account.search_read([], names))
        # Odoo 15/16: the web client reads with web_search_read (no web_read) and onchange takes a
        # {field: '1' or ''} spec.
        self.assertNoSecret(Account.web_search_read([('id', '=', self.account.id)],
                                                    [n for n in names if n not in ('rule_ids',)]))
        self.assertNoSecret(Account.onchange({}, [], {n: '' for n in ('name', 'client_secret_input', 'secret_state')}))
        self.assertNoSecret(Account.browse(self.account.id).export_data(['name', 'client_secret_input', 'secret_state']))
        self.assertEqual(Account.browse(self.account.id).client_secret_input, False)
        self.assertIn('client secret set', Account.browse(self.account.id).secret_state)
        # The secret store has no access right for anybody, administrators included.
        for user in (self.admin, self.manager, self.user):
            with self.assertRaises(AccessError):
                self.env['elaf.cloud.secret'].with_user(user).search_read([], ['value'])
            with self.assertRaises(AccessError):
                self.env['elaf.cloud.oauth.state'].with_user(user).search_read([], ['verifier'])
        # Managers (not administrators) never get the credential fields.
        self.assertNotIn('client_secret_input', self.env['elaf.cloud.account'].with_user(self.manager).fields_get())

    def test_secrets_never_in_logs_or_errors(self):
        att = self.attach()
        refresh_value = '1//' + 'REFRESH-TOKEN-SECRET'
        self.router.queue = [FakeResponse(400, {'error': 'invalid_grant',
                                                'error_description': 'refresh_token %s revoked' % refresh_value})]
        with self.assertLogs('odoo.addons.elaf_cloud_docs_lite', level='DEBUG') as logs:
            import logging
            logging.getLogger('odoo.addons.elaf_cloud_docs_lite').debug('probe')
            self.run_queue()
        job = self.jobs(attachment_id=att.id)
        for text in [job.error, self.account.last_error] + self.env['elaf.cloud.log'].search([]).mapped('message') \
                + logs.output:
            for secret in SECRETS:
                self.assertNotIn(secret, text or '')

    def test_protected_account_fields(self):
        for vals in ({'state': 'connected'}, {'last_error': 'x'}, {'quota_used': 1}, {'connected_as': 'x'}):
            with self.assertRaises(UserError):
                self.account.with_user(self.admin).write(vals)
        with self.assertRaises(UserError):
            self.env['elaf.cloud.account'].with_user(self.admin).create({'name': 'x', 'state': 'demo'})
        with self.assertRaises(AccessError):
            self.account.with_user(self.manager).write({'name': 'managers cannot edit credentials'})
        with self.assertRaises(AccessError):
            self.account.with_user(self.manager).action_test_connection()

    def test_attachment_cloud_link_not_user_writable(self):
        att = self.attach()
        self.run_queue()
        other = self.attach(name='other.txt')
        other.with_user(self.admin).write({'elaf_cloud_file_id': self.file_of(att).id})
        self.assertFalse(other.elaf_cloud_file_id)

    def test_log_is_append_only(self):
        self.attach()
        self.run_queue()
        line = self.env['elaf.cloud.log'].search([], limit=1)
        self.assertTrue(line)
        for user in (self.manager, self.admin):
            with self.assertRaises(UserError):
                line.with_user(user).write({'message': 'x'})
            with self.assertRaises(UserError):
                line.with_user(user).unlink()
            with self.assertRaises(UserError):
                self.env['elaf.cloud.log'].with_user(user).with_context(elaf_cloud_log_internal=True).create(
                    {'event': 'uploaded'})
        with self.assertRaises(UserError):
            line.sudo().write({'message': 'even as superuser'})
        with self.assertRaises(AccessError):
            self.env['elaf.cloud.log'].with_user(self.user).search([])

    def test_test_connection_rate_limited(self):
        self.account.with_user(self.admin).action_test_connection()
        with self.assertRaisesRegex(UserError, "wait"):
            self.account.with_user(self.admin).action_test_connection()
        self.account.sudo().last_test_at = fields.Datetime.now() - timedelta(seconds=30)
        result = self.account.with_user(self.admin).action_test_connection()
        self.assertEqual(result['params']['type'], 'success')
        self.assertTrue(all(c['timeout'] == 20 for c in self.router.calls), "interactive calls bounded by 20 s")


@tagged('post_install', '-at_install')
class TestCloudOauth(CloudCommon):

    def start(self, user=None):
        self.account._elaf_set_secret('refresh_token', False)
        action = self.account.with_user(user or self.admin).action_oauth_connect()
        query = parse_qs(urlparse(action['url']).query)
        return query['state'][0], query['code_challenge'][0]

    def test_state_is_hashed_single_use_and_bound(self):
        state, challenge = self.start()
        record = self.env['elaf.cloud.oauth.state'].sudo().search([('account_id', '=', self.account.id)])
        self.assertNotEqual(record.state_hash, state, "only a hash of the state is stored")
        self.assertEqual(b64url(hashlib.sha256(record.verifier.encode()).digest()), challenge, "PKCE S256")
        self.assertAlmostEqual(record.expires_at, fields.Datetime.now() + timedelta(minutes=10), delta=timedelta(seconds=5))
        # Wrong user.
        rec, problem = self.env['elaf.cloud.oauth.state'].with_user(self.manager)._elaf_consume(state)
        self.assertIn('another user', problem)
        # Burned even after the failure: the right user can no longer use it.
        rec, problem = self.env['elaf.cloud.oauth.state'].with_user(self.admin)._elaf_consume(state)
        self.assertIn('already used', problem)

    def test_expired_and_unknown(self):
        state, _challenge = self.start()
        record = self.env['elaf.cloud.oauth.state'].sudo().search([('account_id', '=', self.account.id)])
        record.expires_at = fields.Datetime.now() - timedelta(seconds=1)
        rec, problem = self.env['elaf.cloud.oauth.state'].with_user(self.admin)._elaf_consume(state)
        self.assertIn('expired', problem)
        rec, problem = self.env['elaf.cloud.oauth.state'].with_user(self.admin)._elaf_consume('forged-state')
        self.assertIn('unknown', problem)
        rec, problem = self.env['elaf.cloud.oauth.state'].with_user(self.admin)._elaf_consume('')
        self.assertTrue(problem)

    def test_successful_exchange_stores_tokens(self):
        state, _challenge = self.start()
        rec, problem = self.env['elaf.cloud.oauth.state'].with_user(self.admin)._elaf_consume(state)
        self.assertFalse(problem)
        self.account.with_user(self.admin)._elaf_oauth_finish('good-code', rec)
        exchange = [c for c in self.drive.token_calls if c['grant_type'] == 'authorization_code'][0]
        self.assertEqual(exchange['code_verifier'], rec.verifier)
        self.assertEqual(exchange['redirect_uri'], self.account._elaf_redirect_uri())
        self.assertEqual(self.account.state, 'connected')
        self.assertEqual(self.account.connected_as, 'drive.owner@example.com')
        self.assertEqual(self.account._elaf_secret('refresh_token'), '1//REFRESH-TOKEN-SECRET')

    def test_connect_needs_administrator_and_credentials(self):
        with self.assertRaises(AccessError):
            self.account.with_user(self.manager).action_oauth_connect()
        self.account._elaf_set_secret('client_secret', False)
        with self.assertRaisesRegex(UserError, "client secret"):
            self.account.with_user(self.admin).action_oauth_connect()


@tagged('post_install', '-at_install')
class TestCloudOauthCallback(HttpSavepointCase):  # Odoo 14: class-level setUpClass needs the savepoint variant
    """The callback route: login required, state checked for the logged-in user."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        guard_network(cls)
        cls.env['elaf.cloud.rule'].with_context(active_test=False).search([]).unlink()
        cls.env['elaf.cloud.account'].with_context(active_test=False).search([]).unlink()
        cls.account = cls.env['elaf.cloud.account'].create({
            'name': 'Callback Drive', 'provider': 'gdrive', 'client_id': 'cid', 'client_secret_input': CLIENT_VALUE})

    def setUp(self):
        super().setUp()
        self.drive = FakeGoogle()
        patcher = patch.object(cloud_http.CloudHttp, '_send', Router(self.drive))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_callback(self):
        self.authenticate('admin', 'admin')
        action = self.account.with_user(self.env.ref('base.user_admin')).action_oauth_connect()
        state = parse_qs(urlparse(action['url']).query)['state'][0]
        response = self.url_open('/elaf_cloud/oauth/callback?state=forged&code=good-code')
        self.assertIn('unknown', response.text)
        response = self.url_open('/elaf_cloud/oauth/callback?state=%s&code=good-code' % state, allow_redirects=False)
        self.assertIn(response.status_code, (302, 303))
        self.env['base'].flush()     # Odoo 15: invalidate_cache does not flush
        self.account.invalidate_cache(ids=self.account.ids)
        self.assertEqual(self.account.state, 'connected')
        response = self.url_open('/elaf_cloud/oauth/callback?state=%s&code=good-code' % state)
        self.assertIn('already used', response.text)
        # Escaped output (provider error text is never rendered as HTML).
        self.account.sudo().last_test_at = fields.Datetime.now() - timedelta(minutes=1)
        action = self.account.with_user(self.env.ref('base.user_admin')).action_oauth_connect()
        state = parse_qs(urlparse(action['url']).query)['state'][0]
        response = self.url_open('/elaf_cloud/oauth/callback?state=%s&error=x&error_description=%%3Cscript%%3Ealert(1)%%3C/script%%3E' % state)
        self.assertNotIn('<script>', response.text)
        self.assertIn('&lt;script&gt;', response.text)

    def test_callback_requires_login(self):
        response = self.url_open('/elaf_cloud/oauth/callback?state=x&code=y', allow_redirects=False)
        self.assertIn(response.status_code, (302, 303))
        self.assertIn('/web/login', response.headers.get('Location', ''))


@tagged('post_install', '-at_install')
class TestCloudAccessAndValidation(CloudCommon):

    def test_rule_domain_must_be_literal_and_readable(self):
        Rule = self.rule.with_user(self.manager)
        for domain in ("__import__('os').system('id')", "[('name', '=', x)]", "[(1, '=', 1)]", "[('name', 'regex', 'a')]",
                       "[('password', '=', 'a')]", "[('nope', '=', 1)]", "[('user_ids.api_key_ids', '!=', False)]",
                       "{'a': 1}", "[('name', '=', open('x'))]"):
            with self.assertRaises(UserError, msg=domain):
                Rule.write({'domain': domain})
        Rule.write({'domain': "['|', ('name', 'ilike', 'CloudT'), ('is_company', '=', True)]"})

    def test_rule_model_and_template_validation(self):
        Rule = self.rule.with_user(self.manager)
        for model in ('ir.config_parameter', 'res.users', 'elaf.cloud.secret', 'res.config.settings'):
            with self.assertRaises(UserError, msg=model):
                Rule.write({'model_id': self.env['ir.model']._get_id(model)})
        for template in ('{password}', '{nope}', '{id', '../{id}', '{is_company}'):
            with self.assertRaises(UserError, msg=template):
                Rule.write({'folder_template': template})
        Rule.write({'folder_template': '{year}/{city}/{name} ({id})'})
        self.assertEqual(self.rule._elaf_folder_parts(self.partner)[-1], 'CloudT Alpha (%s)' % self.partner.id)

    def test_record_panel_uses_viewer_rights(self):
        att = self.attach()
        self.run_queue()
        data = self.env['elaf.cloud.dashboard'].with_user(self.user).get_record_panel('res.partner', self.partner.id)
        self.assertEqual([f['name'] for f in data['files']], ['doc.txt'])
        self.assertEqual(data['files'][0]['state'], 'synced')
        self.assertTrue(data['folder_url'].startswith('https://drive.google.com/drive/folders/'))
        self.assertEqual(data['can_sync'], self.env['elaf.cloud.edition']._elaf_cloud_is_pro())
        with self.assertRaises(AccessError):
            self.env['elaf.cloud.dashboard'].with_user(self.outsider).get_record_panel('res.partner', self.partner.id)
        # A record the viewer may not read.
        private = self.env['ir.config_parameter'].sudo().search([], limit=1)
        with self.assertRaises(AccessError):
            self.env['elaf.cloud.dashboard'].with_user(self.user).get_record_panel('ir.config_parameter', private.id)
        with self.assertRaises(UserError):
            self.env['elaf.cloud.dashboard'].with_user(self.user).get_record_panel('no.such.model', 1)
        self.assertTrue(self.env['elaf.cloud.dashboard'].with_user(self.user).has_cloud_rule('res.partner'))
        self.assertFalse(self.env['elaf.cloud.dashboard'].with_user(self.outsider).has_cloud_rule('res.partner'))
        self.assertTrue(att)

    def test_dashboard_is_for_managers(self):
        self.attach()
        self.run_queue()
        data = self.env['elaf.cloud.dashboard'].with_user(self.manager).get_dashboard_data()
        self.assertEqual(data['kpis']['files_total'], 1)
        self.assertEqual(data['kpis']['accounts_connected'], 1)
        if not self.env['elaf.cloud.edition']._elaf_cloud_is_pro():
            self.assertFalse(data['is_pro'])
            self.assertTrue(data['locked'])
            self.assertEqual(data['milestone'], 'first')
        self.env['base'].flush()     # Odoo 15: invalidate_cache does not flush
        self.env['base'].invalidate_cache()
        rows = self.env['elaf.cloud.dashboard'].with_user(self.manager).get_dashboard_data()['rules']
        self.assertTrue(rows and all(row['model'] for row in rows))
        self.env['base'].flush()     # Odoo 15: invalidate_cache does not flush
        self.env['base'].invalidate_cache()
        self.rule.with_user(self.manager)._elaf_token_values(self.env['res.partner'].search([], limit=1), as_user=True)
        for user in (self.user, self.outsider):
            with self.assertRaises(AccessError):
                self.env['elaf.cloud.dashboard'].with_user(user).get_dashboard_data()
            with self.assertRaises(AccessError):
                self.env['elaf.cloud.dashboard'].with_user(user).run_now()

    def test_jobs_and_files_read_only(self):
        self.attach()
        job = self.jobs()[:1]
        with self.assertRaises(AccessError):
            job.with_user(self.manager).write({'state': 'done'})
        with self.assertRaises(AccessError):
            self.env['elaf.cloud.job'].with_user(self.manager).create({'account_id': self.account.id, 'action': 'upload'})
        with self.assertRaises(AccessError):
            job.with_user(self.user).read(['state'])

    def test_settings_interval_and_uninstall_hook(self):
        settings = self.env['res.config.settings'].with_user(self.admin).create({'elaf_cloud_interval': 15,
                                                                                 'elaf_cloud_batch': 9999})
        settings.execute()
        cron = self.env.ref('elaf_cloud_docs_lite.cron_cloud_queue')
        self.assertEqual((cron.interval_number, cron.interval_type), (15, 'minutes'))
        ICP = self.env['ir.config_parameter'].sudo()
        self.assertEqual(ICP.get_param('elaf_cloud_docs_lite.batch_size'), '500')
        ICP.set_param('elaf_cloud_docs_lite.first_prompt_done', '1')
        uninstall_hook(self.env)
        self.assertFalse(ICP.search([('key', '=like', 'elaf_cloud_docs_lite.%')]))
