import base64
from datetime import timedelta
from unittest.mock import patch

from odoo import api, fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.elaf_cloud_docs_lite.models.cloud_job import ElafCloudJob

from .common import CloudCommon, FakeResponse


@tagged('post_install', '-at_install')
class TestCloudEngine(CloudCommon):

    def test_enqueue_on_create_write_unlink(self):
        att = self.attach()
        jobs = self.jobs(attachment_id=att.id)
        self.assertEqual(len(jobs), 1)
        self.assertEqual((jobs.action, jobs.state, jobs.key, jobs.account_id), ('upload', 'pending', 'att:%s' % att.id, self.account))
        att.write({'name': 'renamed.txt'})
        att.write({'datas': base64.b64encode(b'v2')})
        self.assertEqual(len(self.jobs(attachment_id=att.id)), 1, "one pending job per attachment (idempotent enqueue)")
        self.assertFalse(self.router.calls, "producers never call the provider")
        other = self.attach(self.other_partner)
        self.assertEqual(len(self.jobs(attachment_id=other.id)), 1, "the cheap producer only checks the model")
        # Binary fields and attachments of models without rule are never queued.
        self.env['ir.attachment'].create({'name': 'x', 'res_model': 'res.partner', 'res_id': self.partner.id,
                                          'res_field': 'image_1920', 'datas': base64.b64encode(b'img')})
        self.env['ir.attachment'].create({'name': 'y', 'res_model': 'res.company', 'res_id': self.company.id,
                                          'datas': base64.b64encode(b'y')})
        self.assertEqual(len(self.jobs()), 2)

    def test_upload_verified_and_logged(self):
        att = self.attach(content=b'hello cloud')
        self.assertEqual(self.run_queue(), 1)
        job = self.jobs(attachment_id=att.id)
        self.assertEqual(job.state, 'done', job.error)
        file = self.file_of(att)
        self.assertEqual(file.state, 'synced')
        self.assertEqual(file.verified, 'checksum')
        self.assertEqual(att.elaf_cloud_file_id, file)
        stored = self.drive.files[file.cloud_id]
        self.assertEqual(stored['content'], b'hello cloud')
        folder = self.drive.files[stored['parents'][0]]
        self.assertEqual(folder['name'], 'CloudT Alpha (%s)' % self.partner.id)
        self.assertEqual(self.drive.files[folder['parents'][0]]['name'], 'Contact')
        self.assertTrue(file.web_url.startswith('https://drive.google.com/'))
        log = self.env['elaf.cloud.log'].search([('job_ref', '=', job.id)])
        self.assertEqual(sorted(log.mapped('event')), ['folder', 'uploaded'])
        self.assertEqual(self.env['elaf.cloud.usage']._elaf_row('files').used, 1)

    def test_rule_domain_filters_records(self):
        att = self.attach(self.other_partner)
        self.run_queue()
        job = self.jobs(attachment_id=att.id)
        self.assertEqual(job.state, 'cancelled')
        self.assertFalse(self.drive_files())

    def test_update_rename_and_unchanged(self):
        att = self.attach(content=b'v1')
        self.run_queue()
        file = self.file_of(att)
        uploads = self.drive.uploads
        # Unchanged: a new job (e.g. a write of another field) sends nothing.
        self.env['elaf.cloud.job']._elaf_enqueue({'account_id': self.account.id, 'action': 'upload',
                                                  'attachment_id': att.id, 'key': 'att:%s' % att.id})
        self.run_queue()
        self.assertEqual(self.drive.uploads, uploads, "idempotent: same content is not sent again")
        att.write({'datas': base64.b64encode(b'v2'), 'name': 'new name.txt'})
        self.run_queue()
        self.assertEqual(self.drive.files[file.cloud_id]['content'], b'v2')
        self.assertEqual(self.drive.files[file.cloud_id]['name'], 'new name.txt')
        self.assertEqual(len(self.drive_files()), 1, "updated in place, no duplicate")
        self.assertEqual(self.env['elaf.cloud.usage']._elaf_row('files').used, 1, "an update is not a new file")

    def test_retried_upload_never_duplicates(self):
        """The upload reached the cloud but the job failed afterwards (crash before commit): the
        retry finds the file by name and content and adopts it."""
        att = self.attach(content=b'once')
        with patch.object(ElafCloudJob, '_elaf_verify', side_effect=RuntimeError('crash after upload')), \
                mute_logger('odoo.addons.elaf_cloud_docs_lite.models.cloud_job'):
            self.run_queue()
        job = self.jobs(attachment_id=att.id)
        self.assertEqual((job.state, job.attempts), ('pending', 1), "an unexpected error is retried later")
        self.assertIn('RuntimeError', job.error)
        self.assertEqual(len(self.drive_files()), 1)
        self.assertEqual(self.env['elaf.cloud.usage']._elaf_row('files').used, 0, "a failed job never consumes")
        job.next_try = fields.Datetime.now() - timedelta(seconds=1)
        self.run_queue()
        self.assertEqual(job.state, 'done', job.error)
        self.assertEqual(len(self.drive_files()), 1, "the retry reused the uploaded file")
        self.assertEqual(self.file_of(att).cloud_id, self.drive_files()[0]['id'])
        self.assertEqual(self.env['elaf.cloud.usage']._elaf_row('files').used, 1)

    def test_same_name_other_content_gets_a_distinct_name(self):
        adapter = self.account._elaf_adapter()
        folder = adapter.ensure_folder(['Odoo', 'Contact', 'CloudT Alpha (%s)' % self.partner.id])
        self.drive.add('doc.txt', folder['id'], b'someone else')
        att = self.attach(content=b'ours')
        self.run_queue()
        names = sorted(f['name'] for f in self.drive_files())
        self.assertEqual(names, ['doc (%s).txt' % att.id, 'doc.txt'])

    def test_conflict_keeps_both(self):
        att = self.attach(content=b'v1')
        self.run_queue()
        file = self.file_of(att)
        cloud_item = self.drive.files[file.cloud_id]
        cloud_item['content'] = b'edited in the cloud'      # changed in the cloud
        cloud_item['version'] += 1
        att.write({'datas': base64.b64encode(b'edited in Odoo')})   # and in Odoo
        self.run_queue()
        job = self.jobs(attachment_id=att.id, state='done')[-1]
        self.assertTrue(file.has_conflict)
        contents = sorted(f['content'] for f in self.drive_files())
        self.assertEqual(contents, [b'edited in Odoo', b'edited in the cloud'])
        copy = [f for f in self.drive_files() if f['content'] == b'edited in the cloud'][0]
        self.assertTrue(copy['name'].startswith('doc (cloud copy '))
        self.assertEqual(self.drive.files[file.cloud_id]['content'], b'edited in Odoo')
        self.assertIn('conflict', self.env['elaf.cloud.log'].search([('job_ref', '=', job.id)]).mapped('event'))

    def test_deleted_in_cloud_is_uploaded_again(self):
        att = self.attach(content=b'v1')
        self.run_queue()
        self.drive.files[self.file_of(att).cloud_id]['trashed'] = True
        att.write({'datas': base64.b64encode(b'v2')})
        self.run_queue()
        self.assertEqual([f['content'] for f in self.drive_files()], [b'v2'])
        self.assertEqual(self.env['elaf.cloud.usage']._elaf_row('files').used, 1, "counted once")

    def test_record_rename_renames_folder(self):
        att = self.attach()
        self.run_queue()
        folder = self.env['elaf.cloud.folder'].sudo().search([('res_id', '=', self.partner.id)])
        self.partner.write({'name': 'CloudT Renamed'})
        self.partner.flush()
        self.env.cr.execute("UPDATE res_partner SET write_date = write_date + interval '1 minute' WHERE id = %s",
                            (self.partner.id,))
        self.partner.invalidate_cache(['write_date'], self.partner.ids)
        self.run_queue()        # scan enqueues the rename, the batch processes it
        self.assertEqual(self.drive.files[folder.cloud_id]['name'], 'CloudT Renamed (%s)' % self.partner.id)
        self.assertEqual(folder.path, 'Odoo/Contact/CloudT Renamed (%s)' % self.partner.id)
        self.assertEqual(len(self.jobs(action='rename')), 1)
        self.run_queue()
        self.assertEqual(len(self.jobs(action='rename')), 1, "debounced: no new rename without a change")

    def test_deleted_record_keeps_folder(self):
        partner = self.env['res.partner'].create({'name': 'CloudT Gone'})
        self.attach(partner)
        self.run_queue()
        folder = self.env['elaf.cloud.folder'].sudo().search([('res_id', '=', partner.id)])
        partner.unlink()
        self.run_queue()
        self.assertEqual(folder.state, 'orphan')
        self.assertFalse(self.drive.files[folder.cloud_id]['trashed'], "Lite never deletes a folder")

    def test_attachment_delete(self):
        att = self.attach()
        self.run_queue()
        file = self.file_of(att)
        att.unlink()
        self.assertEqual(file.state, 'local_deleted')
        self.assertFalse(self.drive.files[file.cloud_id]['trashed'], "kept by default")
        self.rule.with_user(self.manager).write({'delete_cloud_copy': True})
        att2 = self.attach(name='second.txt')
        self.run_queue()
        file2 = self.file_of(att2)
        att2.unlink()
        job = self.jobs(action='delete')
        self.assertEqual(job.file_id, file2)
        self.run_queue()
        self.assertEqual(job.state, 'done')
        self.assertTrue(self.drive.files[file2.cloud_id]['trashed'], "moved to the provider's trash, recoverable")

    def test_transient_failure_retries_later(self):
        att = self.attach()
        self.router.queue = [FakeResponse(503, {'error': {'message': 'Backend Error'}})] * 6
        self.run_queue()
        job = self.jobs(attachment_id=att.id)
        self.assertEqual(job.state, 'pending')
        self.assertEqual(job.attempts, 1)
        self.assertGreater(job.next_try, fields.Datetime.now())
        self.assertIn('Backend Error', job.error)
        self.assertEqual(self.env['elaf.cloud.log'].search([('job_ref', '=', job.id)]).event, 'retry')
        # Not due yet: nothing happens; due: it succeeds.
        self.run_queue()
        self.assertEqual(job.attempts, 1)
        job.next_try = fields.Datetime.now() - timedelta(seconds=1)
        self.run_queue()
        self.assertEqual(job.state, 'done')

    def test_permanent_failure_and_retry_action(self):
        att = self.attach()
        self.router.queue = [FakeResponse(403, {'error': {'message': 'The user does not have sufficient permissions',
                                                          'errors': [{'reason': 'insufficientFilePermissions'}]}})]
        self.run_queue()
        job = self.jobs(attachment_id=att.id)
        self.assertEqual(job.state, 'failed')
        with self.assertRaises(UserError):
            job.with_user(self.user).action_retry()
        self.env['elaf.cloud.dashboard'].with_user(self.manager).retry_job(job.id)
        self.assertEqual((job.state, job.attempts), ('pending', 0))
        self.run_queue()
        self.assertEqual(job.state, 'done')

    def test_auth_failure_puts_account_in_error(self):
        att = self.attach()
        self.drive.refresh_ok = False
        self.run_queue()
        job = self.jobs(attachment_id=att.id)
        self.assertEqual(self.account.state, 'error')
        self.assertIn('Connect', self.account.last_error)
        self.assertEqual((job.state, job.attempts), ('pending', 0), "waits for the reconnection, not an attempt")
        calls = len(self.router.calls)
        self.run_queue()
        self.assertEqual(len(self.router.calls), calls, "an account in error is skipped")

    def test_account_lock_skip_locked(self):
        """A second worker holding the account row: the queue skips the account (SKIP LOCKED)."""
        self.attach()
        registry = self.env.registry
        with registry.cursor() as cr1:
            env1 = api.Environment(cr1, self.env.uid, {})
            cr1.execute("INSERT INTO elaf_cloud_account (name, provider, company_id, state, active, sequence) "
                        "VALUES ('Lock test', 'gdrive', %s, 'draft', true, 10) RETURNING id", (self.company.id,))
            account = env1['elaf.cloud.account'].browse(cr1.fetchone()[0])
            cr1.commit()
            try:
                with registry.cursor() as cr2, mute_logger('odoo.sql_db'):
                    cr2.execute("SELECT id FROM elaf_cloud_account WHERE id = %s FOR UPDATE", (account.id,))
                    self.assertFalse(env1['elaf.cloud.job']._elaf_lock_account(account.id))
                    cr2.rollback()
                self.assertTrue(env1['elaf.cloud.job']._elaf_lock_account(account.id))
            finally:
                cr1.rollback()
                cr1.execute("DELETE FROM elaf_cloud_account WHERE id = %s", (account.id,))
                cr1.commit()
        with patch.object(ElafCloudJob, '_elaf_lock_account', return_value=False):
            self.assertEqual(self.run_queue(), 0)
        self.assertFalse(self.router.calls)

    def test_demo_account_is_never_processed(self):
        self.account.sudo().write({'state': 'demo'})
        self.attach()
        self.assertEqual(self.run_queue(), 0)
        self.assertFalse(self.router.calls)

    def test_large_file_is_streamed_from_the_filestore(self):
        from odoo.addons.elaf_cloud_docs_lite.models.adapters import gdrive
        data = b'0123456789abcdef' * 40000       # 640 KB
        att = self.attach(name='big.bin', content=data)
        self.assertTrue(att.store_fname)
        with patch.object(gdrive, 'CHUNK', 128 * 1024), patch.object(gdrive.GoogleDriveAdapter, 'chunk_size', 256 * 1024):
            self.run_queue()
        file = self.file_of(att)
        self.assertEqual(file.state, 'synced')
        self.assertEqual(self.drive.files[file.cloud_id]['content'], data)
        self.assertEqual(len([c for c in self.router.calls if c['method'] == 'PUT']), 3)
