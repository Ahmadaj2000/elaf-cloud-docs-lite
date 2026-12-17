import unittest
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from odoo.addons.elaf_cloud_docs_lite.models import cloud_edition

from .common import CloudCommon


def pro_installed(env):
    return env['elaf.cloud.edition']._elaf_cloud_is_pro()


@tagged('post_install', '-at_install')
class TestCloudLiteLimits(CloudCommon):
    """Lite edition limits (skipped when Pro is installed: Pro removes them)."""

    def setUp(self):
        super().setUp()
        if pro_installed(self.env):
            raise unittest.SkipTest("Pro installed: the Lite limits do not apply.")

    def set_used(self, n):
        self.env.cr.execute("UPDATE elaf_cloud_usage SET used = %s WHERE key = 'files'", (n,))
        self.env['elaf.cloud.usage'].invalidate_model()

    def test_second_account_refused(self):
        with self.assertRaisesRegex(UserError, "1 cloud account"):
            self.env['elaf.cloud.account'].with_user(self.admin).create({'name': 'Second', 'provider': 'gdrive'})
        # Archived accounts count too.
        self.account.with_user(self.admin).write({'active': False})
        with self.assertRaisesRegex(UserError, "1 cloud account"):
            self.env['elaf.cloud.account'].with_user(self.admin).create({'name': 'Second', 'provider': 'gdrive'})

    def test_pro_providers_refused(self):
        for provider in ('onedrive', 'dropbox', 's3'):
            with self.assertRaisesRegex(UserError, "Pro edition"):
                self.account.with_user(self.admin).write({'provider': provider})

    def test_second_rule_refused(self):
        with self.assertRaisesRegex(UserError, "1 folder rule"):
            self.env['elaf.cloud.rule'].with_user(self.manager).create({
                'name': 'Two', 'account_id': self.account.id, 'model_id': self.env['ir.model']._get_id('res.partner')})

    def test_pro_rule_options_refused_on_every_path(self):
        Rule = self.env['elaf.cloud.rule'].with_user(self.manager)
        for vals in ({'direction': 'two_way'}, {'storage_mode': 'cloud_only'}, {'on_archive': 'move'},
                     {'on_delete': 'move'}, {'on_delete': 'delete'}):
            with self.assertRaisesRegex(UserError, "Pro edition"):
                self.rule.with_user(self.manager).write(vals)
            with self.assertRaisesRegex(UserError, "Pro edition"):
                Rule.create(dict({'name': 'x', 'account_id': self.account.id,
                                  'model_id': self.partner_model.id}, **vals))

    def test_file_cap_queues_needs_pro(self):
        self.set_used(199)
        first = self.attach(name='199.txt')
        second = self.attach(name='200.txt')
        self.run_queue()
        self.assertEqual(self.file_of(first).state, 'synced')
        job = self.jobs(attachment_id=second.id)
        self.assertEqual(job.state, 'needs_pro')
        self.assertEqual(self.file_of(second).state, 'needs_pro')
        self.assertEqual([f['name'] for f in self.drive_files()], ['199.txt'], "the 201st file is not uploaded")
        usage = self.env['elaf.cloud.edition']._elaf_usage()
        self.assertEqual((usage['files_used'], usage['needs_pro'], usage['files_full']), (200, 1, True))
        self.assertEqual(self.env['elaf.cloud.edition']._elaf_milestone(usage), 'exhausted')
        self.assertIn('needs_pro', self.env['elaf.cloud.log'].search([('job_ref', '=', job.id)]).mapped('event'))

    def test_never_hostage(self):
        att = self.attach(content=b'v1')
        self.run_queue()
        self.set_used(200)
        # Updates and renames of synced files keep working after the cap.
        att.write({'datas': b'djI=', 'name': 'still works.txt'})
        self.run_queue()
        self.assertEqual(self.file_of(att).name, 'still works.txt')
        self.assertEqual(self.drive.files[self.file_of(att).cloud_id]['content'], b'v2')
        # Rules stay editable, the account removable.
        self.rule.with_user(self.manager).write({'name': 'Renamed rule', 'folder_template': '{record_name} ({id})'})
        self.env['elaf.cloud.dashboard'].with_user(self.manager).get_dashboard_data()
        self.rule.unlink()
        self.account.with_user(self.admin).unlink()

    def test_counter_never_decreases(self):
        att = self.attach()
        self.run_queue()
        att.unlink()
        self.assertEqual(self.env['elaf.cloud.usage']._elaf_row('files').used, 1)

    def test_failed_upload_does_not_consume(self):
        from .common import FakeResponse
        self.attach()
        self.router.queue = [None] * 0 + [FakeResponse(500, {'error': {'message': 'x'}})] * 5
        self.run_queue()
        self.assertEqual(self.env['elaf.cloud.usage']._elaf_row('files').used, 0)

    def test_caps_switch_keeps_functional_limits(self):
        with patch.object(cloud_edition, 'ELAF_USAGE_CAPS_ENABLED', False):
            self.set_used(200)
            att = self.attach()
            self.run_queue()
            self.assertEqual(self.file_of(att).state, 'synced', "no file cap when the switch is off")
            with self.assertRaisesRegex(UserError, "1 cloud account"):
                self.env['elaf.cloud.account'].with_user(self.admin).create({'name': 'Second', 'provider': 'gdrive'})
            with self.assertRaisesRegex(UserError, "Pro edition"):
                self.rule.with_user(self.manager).write({'direction': 'two_way'})

    def test_second_company_refused(self):
        """Lite serves one company: the only account may move to another company (L7), but then
        nothing may be bound to the first one."""
        other = self.env['res.company'].create({'name': 'CloudT Other Co'})
        self.admin.write({'company_ids': [Command.link(other.id)]})
        self.account.with_user(self.admin).write({'company_id': other.id})
        self.assertEqual(self.account.company_id, other)
        Edition = self.env['elaf.cloud.edition']
        with self.assertRaisesRegex(UserError, "one company"):
            Edition._elaf_check_company(self.company)
        Edition._elaf_check_company(self.company, exclude_ids=self.account.ids)

    def test_usage_rows_are_not_writable(self):
        row = self.env['elaf.cloud.usage']._elaf_row('files')
        for user in (self.user, self.manager, self.admin):
            with self.assertRaises(UserError):
                row.with_user(user).write({'used': 0})
            with self.assertRaises(UserError):
                row.with_user(user).unlink()
            with self.assertRaises(UserError):
                self.env['elaf.cloud.usage'].with_user(user).create({'key': 'x'})
        with self.assertRaises(UserError):
            row.with_context(elaf_cloud_usage_internal=True).with_user(self.admin).write({'used': 0})
        self.assertTrue(row.with_user(self.user).used is not None)

    def test_concurrent_consumption_is_serialised(self):
        """The cap check and the increment are one SQL statement (no read-then-write race)."""
        self.set_used(199)
        Usage = self.env['elaf.cloud.usage']
        self.assertTrue(Usage._elaf_consume())
        self.assertFalse(Usage._elaf_consume())
        self.assertEqual(Usage._elaf_row('files').used, 200)

    def test_comparison_discloses_limits(self):
        data = self.env['elaf.cloud.dashboard'].with_user(self.user).get_edition_comparison()
        text = ' '.join(data['limits'])
        for needle in ('Google Drive only', '1 cloud account', '1 folder rule', '200 files', 'One company'):
            self.assertIn(needle, text)
        self.assertEqual(data['pro_url'], 'https://apps.odoo.com/apps/modules/18.0/elaf_cloud_docs')
        with self.assertRaises(AccessError):
            self.env['elaf.cloud.dashboard'].with_user(self.outsider).get_edition_comparison()
