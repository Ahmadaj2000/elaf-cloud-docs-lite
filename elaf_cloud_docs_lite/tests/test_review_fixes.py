"""Regressions for the review findings (qa/cloud/REVIEW_FIXES.md)."""
import base64
import os
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import psycopg2

from odoo import api, fields
from odoo.exceptions import AccessError, UserError
from odoo.modules.registry import Registry
from odoo.tests import tagged
from odoo.tests.common import HttpSavepointCase
from odoo.tools import mute_logger

from odoo.addons.elaf_cloud_docs_lite import FLOOR_PARAM, post_init_hook, uninstall_hook
from odoo.addons.elaf_cloud_docs_lite.models import cloud_file, cloud_http
from odoo.addons.elaf_cloud_docs_lite.models.cloud_compat import check_access
from odoo.addons.elaf_cloud_docs_lite.models.cloud_job import MAX_ATTEMPTS
from odoo.addons.elaf_cloud_docs_lite.models.cloud_names import sanitize_keeping

from .common import CLIENT_VALUE, CloudCommon, FakeGoogle, FakeResponse, Router, guard_network

# The real transport method (the tests replace it with the fake router in setUp).
REAL_SEND = cloud_http.CloudHttp._send


@tagged('post_install', '-at_install')
class TestReviewEngine(CloudCommon):

    # ------------------------------------------------------------------ D1 / L1
    def test_log_line_while_account_is_locked(self):
        """The queue holds the account row while it works; a log line written on its own (real)
        cursor must not wait for it (FOR NO KEY UPDATE lets the foreign key check through). With
        a lock that blocks, the insert hits the statement timeout and the test fails (no hang)."""
        registry = self.env.registry
        real_cursor = Registry.cursor

        def cursor_with_timeout(reg, *args, **kwargs):
            cr = real_cursor(reg, *args, **kwargs)
            cr.execute("SELECT set_config('statement_timeout', '5000', true)")
            return cr

        with registry.cursor() as cr1:
            env1 = api.Environment(cr1, self.env.uid, {})
            cr1.execute("INSERT INTO elaf_cloud_account (name, provider, company_id, state, active, sequence) "
                        "VALUES ('Lock log test', 'gdrive', %s, 'draft', true, 10) RETURNING id", (self.company.id,))
            account_id = cr1.fetchone()[0]
            cr1.commit()
            try:
                self.assertTrue(env1['elaf.cloud.job']._elaf_lock_account(account_id))
                with patch.object(cloud_file, 'in_test_mode', return_value=False), \
                        patch.object(Registry, 'cursor', cursor_with_timeout), mute_logger('odoo.sql_db'):
                    env1['elaf.cloud.log']._elaf_log({'account_id': account_id, 'event': 'skipped',
                                                      'message': 'written while the account is locked'})
                # Committed on its own cursor (visible before the locking transaction ends).
                with real_cursor(registry) as cr3:
                    cr3.execute("SELECT count(*) FROM elaf_cloud_log WHERE account_id = %s", (account_id,))
                    self.assertEqual(cr3.fetchone()[0], 1)
            finally:
                cr1.rollback()
                cr1.execute("DELETE FROM elaf_cloud_log WHERE account_id = %s", (account_id,))
                cr1.execute("DELETE FROM elaf_cloud_account WHERE id = %s", (account_id,))
                cr1.commit()

    def test_throttle_lock_lets_foreign_keys_through(self):
        """The test-connection throttle locks with FOR NO KEY UPDATE too (source check)."""
        import inspect
        from odoo.addons.elaf_cloud_docs_lite.models.cloud_account import ElafCloudAccount
        source = inspect.getsource(ElafCloudAccount)
        self.assertNotIn('FOR UPDATE"', source)
        self.assertIn('FOR NO KEY UPDATE', source)

    # ------------------------------------------------------------------ D2 / D11 / L5
    def test_claim_counts_attempts_and_skips_cancelled(self):
        att = self.attach()
        job = self.jobs(attachment_id=att.id)
        self.assertTrue(job._elaf_claim())
        self.assertEqual(job.attempts, 1)
        self.assertGreater(job.next_try, fields.Datetime.now() + timedelta(minutes=10), "leased")
        self.assertFalse(job._elaf_claim(), "a leased job is not claimed twice")
        job._elaf_unclaim()
        self.assertEqual(job.attempts, 0)
        job.write({'state': 'cancelled'})
        self.assertFalse(job._elaf_claim(), "a job cancelled meanwhile is skipped")
        self.assertEqual(self.run_queue(), 0)
        self.assertFalse(self.router.calls)

    def test_interrupted_job_ends_failed(self):
        att = self.attach()
        job = self.jobs(attachment_id=att.id)
        job.write({'attempts': MAX_ATTEMPTS})
        self.run_queue()
        self.assertEqual(job.state, 'failed')
        self.assertIn('Interrupted', job.error)
        self.assertFalse(self.drive_files(), "never sent")

    def test_job_success_resets_lease(self):
        att = self.attach()
        self.run_queue()
        job = self.jobs(attachment_id=att.id)
        self.assertEqual((job.state, job.attempts), ('done', 1))

    # ------------------------------------------------------------------ D3 / D4 / D16
    def test_missing_filestore_file_is_never_uploaded_empty(self):
        att = self.attach(name='gone.txt', content=b'content of a file that disappears 4711')
        path = att._full_path(att.store_fname)
        self.assertTrue(os.path.isfile(path))
        os.rename(path, path + '.away')
        try:
            self.run_queue()
        finally:
            os.rename(path + '.away', path)
        job = self.jobs(attachment_id=att.id)
        self.assertEqual(job.state, 'pending', "transient: tried again later")
        self.assertIn('file store', job.error)
        self.assertFalse(self.drive_files(), "nothing was sent")
        job.write({'next_try': fields.Datetime.now()})
        self.run_queue()
        self.assertEqual(self.drive_files('gone.txt')[0]['content'], b'content of a file that disappears 4711')

    def test_corrupt_filestore_file_is_not_sent(self):
        content = b'the original bytes 0815'
        att = self.attach(name='bad.txt', content=content)
        path = att._full_path(att.store_fname)
        with open(path, 'wb') as handle:
            handle.write(b'X' * len(content))
        try:
            self.run_queue()
        finally:
            with open(path, 'wb') as handle:
                handle.write(content)
        self.assertEqual(self.jobs(attachment_id=att.id).state, 'pending')
        self.assertFalse(self.drive_files())

    # ------------------------------------------------------------------ D5
    def test_one_live_row_per_cloud_object(self):
        a1, a2 = self.attach(name='a.txt'), self.attach(name='b.txt', content=b'other')
        File = self.env['elaf.cloud.file'].sudo()
        vals = {'account_id': self.account.id, 'cloud_id': 'same-object', 'state': 'synced', 'res_model': 'res.partner',
                'res_id': self.partner.id}
        File.create(dict(vals, attachment_id=a1.id))
        with self.assertRaises(psycopg2.IntegrityError), mute_logger('odoo.sql_db'), self.env.cr.savepoint():
            File.create(dict(vals, attachment_id=a2.id))
        # A row that no longer maps the object does not block it.
        File.create(dict(vals, attachment_id=a2.id, state='local_deleted'))

    def test_same_name_twice_gets_two_cloud_files(self):
        first = self.attach(name='same.txt', content=b'one')
        second = self.attach(name='same.txt', content=b'two')
        self.run_queue()
        f1, f2 = self.file_of(first), self.file_of(second)
        self.assertTrue(f1.cloud_id and f2.cloud_id)
        self.assertNotEqual(f1.cloud_id, f2.cloud_id)
        self.assertNotEqual(f1.name, f2.name)
        # The alternative name is kept across updates (not renamed back and forth).
        name = f2.name
        second.write({'raw': b'two v2'})
        self.run_queue()
        self.assertEqual(self.file_of(second).name, name)

    # ------------------------------------------------------------------ S1
    def test_long_record_name_keeps_its_id(self):
        long_name = 'CloudT ' + 'x' * 400
        p1 = self.env['res.partner'].create({'name': long_name})
        p2 = self.env['res.partner'].create({'name': long_name})
        parts1, parts2 = self.rule._elaf_folder_parts(p1), self.rule._elaf_folder_parts(p2)
        self.assertNotEqual(parts1[-1], parts2[-1])
        self.assertIn(str(p1.id), parts1[-1])
        self.assertTrue(parts1[-1].endswith('(%s)' % p1.id))
        self.assertEqual(sanitize_keeping('a' * 300, ' (42)', '', 'gdrive')[-5:], ' (42)')

    def test_template_id_must_stand_alone(self):
        Rule = self.rule.with_user(self.manager)
        for template in ('{model_label}/X{id}', '{model_label}/{id}9', '{model_label}/{record_name}{id}',
                         '/'.join(['a'] * 7) + '/{id}'):
            with self.assertRaises(UserError, msg=template):
                Rule.write({'folder_template': template})
        Rule.write({'folder_template': '{model_label}/{record_name} - {id}'})

    def test_cloud_folder_of_another_record_is_refused(self):
        """A per-record folder ({id}) that resolves to a cloud folder already owned by another
        record's folder row: nothing is stored in it."""
        self.attach()
        self.run_queue()
        folder = self.env['elaf.cloud.folder'].sudo().search([('res_id', '=', self.partner.id)])
        p2 = self.env['res.partner'].create({'name': 'CloudT Gamma'})
        folder.write({'res_id': p2.id})            # the cloud folder now belongs to another record
        att = self.attach(name='second.txt', content=b'second')
        self.run_queue()
        job = self.jobs(attachment_id=att.id)
        self.assertEqual(job.state, 'failed', job.error)
        self.assertIn('already belongs to another record', job.error)
        self.assertFalse(self.drive_files('second.txt'))

    # ------------------------------------------------------------------ S2 / S6 / S9 / masks
    def _hide(self, partner):
        """A global record rule hiding ``partner`` from everyone (but superuser)."""
        self.env['ir.rule'].create({'name': 'hide one partner', 'model_id': self.partner_model.id,
                                    'domain_force': "[('id', '!=', %d)]" % partner.id})
        self.env['base'].flush()     # Odoo 15: invalidate_cache does not flush
        self.env['base'].invalidate_cache()

    def test_rule_scope_must_be_visible(self):
        hidden = self.env['res.partner'].create({'name': 'CloudT Hidden'})
        self._hide(hidden)
        with self.assertRaises(UserError):
            self.rule.with_user(self.manager).write({'domain': "[('name', '=like', 'CloudT %')]",
                                                     'folder_template': '{model_label}/{record_name} ({id})'})
        self.rule.with_user(self.manager).write({'domain': "[('name', '=', 'CloudT Alpha')]"})

    def test_preview_uses_the_viewer_rights(self):
        parent = self.env['res.partner'].create({'name': 'CloudT Secret Parent', 'is_company': True})
        self.env['res.partner'].create({'name': 'CloudT Child', 'parent_id': parent.id})
        self.rule.sudo().write({'folder_template': '{model_label}/{parent_id}/{record_name} ({id})'})
        rule = self.rule.with_user(self.manager)
        self.assertIn('Secret', rule.template_preview or '')
        self._hide(parent)
        self.env['base'].flush()     # Odoo 15: invalidate_cache does not flush
        rule.invalidate_cache(ids=rule.ids)
        self.assertNotIn('Secret', rule.template_preview or '')

    def test_record_panel_hides_unreadable_path(self):
        parent = self.env['res.partner'].create({'name': 'CloudT Secret Parent', 'is_company': True})
        self.partner.parent_id = parent
        self.rule.sudo().write({'folder_template': '{model_label}/{parent_id}/{record_name} ({id})'})
        self.attach()
        self.run_queue()
        Dashboard = self.env['elaf.cloud.dashboard'].with_user(self.user)
        self.assertIn('Secret', Dashboard.get_record_panel('res.partner', self.partner.id)['folder_path'])
        self._hide(parent)
        self.assertEqual(Dashboard.get_record_panel('res.partner', self.partner.id)['folder_path'], '')

    def test_names_of_unreadable_records_are_masked(self):
        hidden = self.env['res.partner'].create({'name': 'CloudT Hidden Name'})
        att = self.attach(record=hidden, name='secret-report.pdf')
        job = self.jobs(attachment_id=att.id)
        self._hide(hidden)
        values = job.with_user(self.manager).read(['record_name', 'attachment_name', 'action'])[0]
        self.assertEqual(values['attachment_name'], '(restricted)')
        self.assertEqual(values['action'], 'upload')
        visible = self.jobs(attachment_id=self.attach().id).with_user(self.manager).read(['attachment_name'])[0]
        self.assertEqual(visible['attachment_name'], 'doc.txt')

    # ------------------------------------------------------------------ S3
    def test_rows_without_company_are_not_shared(self):
        other = self.env['res.company'].create({'name': 'CloudT Other Co'})
        Log = self.env['elaf.cloud.log'].sudo().with_context(elaf_cloud_log_internal=True)
        line = Log.create({'event': 'skipped', 'message': 'other company line', 'company_id': other.id})
        self.assertNotIn(line, self.env['elaf.cloud.log'].with_user(self.manager).search([]))
        rules = self.env['ir.rule'].sudo().search([('model_id.model', 'in', ('elaf.cloud.job', 'elaf.cloud.log'))])
        for rule in rules:
            self.assertNotIn("('company_id', '=', False)", rule.domain_force)

    # ------------------------------------------------------------------ S5
    def test_detached_attachment_needs_the_original_record(self):
        hidden = self.env['res.partner'].create({'name': 'CloudT Hidden Owner'})
        att = self.attach(record=hidden, name='detached.txt')
        file = self.env['elaf.cloud.file'].sudo().create({
            'attachment_id': att.id, 'account_id': self.account.id, 'res_model': 'res.partner', 'res_id': hidden.id,
            'state': 'deleted_cloud', 'orig_res_model': 'res.partner', 'orig_res_id': hidden.id})
        att.with_context(elaf_cloud_no_enqueue=True).write({'res_model': 'elaf.cloud.file', 'res_id': file.id})
        check_access(self.env['ir.attachment'].browse(att.id).with_user(self.manager), 'read')
        self._hide(hidden)
        with self.assertRaises(AccessError):
            check_access(self.env['ir.attachment'].browse(att.id).with_user(self.manager), 'read')

    # ------------------------------------------------------------------ L2 / L3 / L7 / L9 / L10 / D14
    def test_cron_is_noupdate(self):
        data = self.env['ir.model.data'].search([('module', '=', 'elaf_cloud_docs_lite'), ('name', '=', 'cron_cloud_queue')])
        self.assertTrue(data.noupdate)

    def test_account_with_cloud_only_files_cannot_be_deleted(self):
        att = self.attach()
        self.env['elaf.cloud.file'].sudo().create({'attachment_id': att.id, 'account_id': self.account.id,
                                                   'cloud_id': 'c1', 'state': 'cloud_only'})
        with self.assertRaisesRegex(UserError, 'cloud-only'):
            self.account.with_user(self.admin).unlink()
        with self.assertRaisesRegex(UserError, 'Cloud-only'):
            uninstall_hook(self.env)

    def test_usage_floor_survives_reinstall(self):
        Usage = self.env['elaf.cloud.usage']
        Usage._elaf_row('files')
        self.env.cr.execute("UPDATE elaf_cloud_usage SET used = 150 WHERE key = 'files'")
        uninstall_hook(self.env)
        self.assertEqual(self.env['ir.config_parameter'].sudo().get_param(FLOOR_PARAM), '150')
        self.env.cr.execute("UPDATE elaf_cloud_usage SET used = 0 WHERE key = 'files'")
        post_init_hook(self.env)
        self.env.cr.execute("SELECT used FROM elaf_cloud_usage WHERE key = 'files'")
        self.assertEqual(self.env.cr.fetchone()[0], 150)

    def test_unchanged_write_enqueues_nothing(self):
        att = self.attach()
        self.run_queue()
        self.assertFalse(self.jobs(state='pending'))
        att.write({'name': att.name})
        self.assertFalse(self.jobs(state='pending'), "same value: nothing queued")
        att.write({'name': 'renamed.txt'})
        self.assertEqual(len(self.jobs(state='pending')), 1)

    # ------------------------------------------------------------------ D8 / D9 / S10 (HTTP layer)
    def test_create_requests_are_not_resent(self):
        calls = []

        def flaky(method, url, **kwargs):
            calls.append((method, url))
            return FakeResponse(503, {'error': {'message': 'backend error'}})
        http = cloud_http.CloudHttp('Test')
        with patch.object(cloud_http.CloudHttp, '_send', lambda self, m, u, **kw: flaky(m, u, **kw)):
            with self.assertRaises(cloud_http.CloudError):
                http.request('POST', 'https://example.invalid/files', retry=False)
            self.assertEqual(len(calls), 1)
            with self.assertRaises(cloud_http.CloudError):
                http.request('GET', 'https://example.invalid/files')
            self.assertGreater(len(calls), 2)

    def test_redirects_are_never_followed(self):
        seen = {}

        def fake_request(method, url, **kwargs):
            seen.update(kwargs)
            return FakeResponse(200, {})
        with patch.object(cloud_http.requests, 'request', fake_request):
            REAL_SEND(cloud_http.CloudHttp('Test'), 'GET', 'https://example.invalid/')
        self.assertIs(seen.get('allow_redirects'), False)

    def test_native_google_files_are_ignored(self):
        folder = self.drive.add('Folder', folder=True)
        self.drive.add('notes.txt', parent=folder['id'], content=b'n')
        doc = self.drive.add('Meeting notes', parent=folder['id'])
        doc['mimeType'] = 'application/vnd.google-apps.document'
        doc.pop('content')
        names = [m['name'] for m in self.account._elaf_adapter().list_folder(folder['id'])]
        self.assertEqual(names, ['notes.txt'])


@tagged('post_install', '-at_install')
class TestReviewCallback(HttpSavepointCase):  # Odoo 14: class-level setUpClass needs the savepoint variant
    """S7: a state is used once, also when the exchange fails and the request rolls back."""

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

    def test_failed_exchange_burns_the_state(self):
        self.authenticate('admin', 'admin')
        action = self.account.with_user(self.env.ref('base.user_admin')).action_oauth_connect()
        state = parse_qs(urlparse(action['url']).query)['state'][0]
        response = self.url_open('/elaf_cloud/oauth/callback?state=%s&code=bad-code' % state)
        self.assertIn('connection failed', response.text)
        response = self.url_open('/elaf_cloud/oauth/callback?state=%s&code=good-code' % state)
        self.assertIn('already used', response.text)
        self.env['base'].flush()     # Odoo 15: invalidate_cache does not flush
        self.account.invalidate_cache(ids=self.account.ids)
        self.assertNotEqual(self.account.state, 'connected')
