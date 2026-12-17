"""The sync queue and its consumer (spec §4: security- and data-critical).

* Producers (attachment create/write/unlink, the folder scan, the two-way poller in Pro) only
  *enqueue*; they never call a provider. Enqueueing is idempotent: one pending job per key.
* The consumer is a cron. For each account it takes ``SELECT ... FOR NO KEY UPDATE SKIP LOCKED`` on
  the account row, so two workers never process the same account (``NO KEY``: the log lines written
  on their own cursor reference the account and must not wait for this lock). Each job is claimed
  (attempt counted, lease set) and committed *before* any network call, runs in its own savepoint
  and is committed on its own: a worker killed by the server limits never blocks the queue, and a
  job interrupted too often ends as Failed.
* Jobs are idempotent: an upload looks the file up by its stored cloud id, or by name in the
  record folder, before creating anything; content already up to date is not sent again.
* Both sides changed since the last sync: both versions are kept (the cloud version is renamed
  with a "(cloud copy <date>)" suffix) and a conflict is logged.
* The consumer runs as superuser for transport only: which attachments a rule covers is decided
  by the rule domain (validated with its author's rights), and nothing is shown to a user here.
"""
import hashlib
import io
import logging
import os
import time
from datetime import timedelta

import psycopg2

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .cloud_account import check_manager
from .cloud_edition import USAGE_FILES
from .cloud_file import in_test_mode
from .cloud_http import CloudError, redact
from .cloud_names import alternative_name, sanitize, suffixed
from .adapters.base import READ_BLOCK, iter_chunks
from .cloud_compat import _, env_gettext, check_access, search_nulls_first, trigger_cron

_logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
DEFAULT_BATCH = 20
BATCH_PARAM = 'elaf_cloud_docs_lite.batch_size'
BUDGET_PARAM = 'elaf_cloud_docs_lite.batch_seconds'
DEFAULT_BUDGET = 60
LEASE_MINUTES = 15
# File states whose cloud id is in use (an object is referenced by one such row only).
LIVE_FILE_STATES = ('pending', 'synced', 'cloud_only', 'needs_pro', 'error')
SCAN_LIMIT = 500
JOB_ACTIONS = [
    ('upload', 'Upload / update file'),
    ('rename', 'Rename or move folder'),
    ('delete', 'Move to trash'),
    ('pull', 'Receive from the cloud'),
    ('restore', 'Bring back into Odoo'),
]
JOB_STATES = [
    ('pending', 'Pending'),
    ('done', 'Done'),
    ('failed', 'Failed'),
    ('needs_pro', 'Needs Pro'),
    ('cancelled', 'Cancelled'),
]


class JobOutcome(Exception):
    """Ends a job early with a final state (not an error)."""

    def __init__(self, state, event, message, vals=None, file_vals=None):
        super(JobOutcome, self).__init__(message)
        self.state = state
        self.event = event
        self.message = message
        self.vals = vals or {}
        self.file_vals = file_vals or {}


class LocalFileMissing(CloudError):
    """The Odoo copy of a file cannot be read (filestore unavailable): nothing is sent."""


def attachment_opener(att):
    """(opener, size) reading the attachment in chunks from the filestore (never all in RAM for
    filestore attachments; database-stored attachments are already in memory).

    A filestore attachment whose file is missing raises :class:`LocalFileMissing` (transient):
    it is never read as empty content, so an empty file is never uploaded in its place."""
    if att.type != 'binary':
        raise CloudError('bad_request', 'not a binary attachment')
    if att.store_fname:
        path = att._full_path(att.store_fname)
        if not os.path.isfile(path):
            raise LocalFileMissing('server', 'filestore file missing')
        return (lambda: open(path, 'rb')), os.path.getsize(path)
    data = att.raw or b''
    return (lambda: io.BytesIO(data)), len(data)


def local_sha1(opener):
    digest = hashlib.sha1()
    for _offset, block in iter_chunks(opener, READ_BLOCK):
        digest.update(block)
    return digest.hexdigest()


class ElafCloudJob(models.Model):
    _name = 'elaf.cloud.job'
    _inherit = ['elaf.cloud.mask.mixin']
    _description = 'Cloud sync job'
    _order = 'id desc'
    _elaf_masked_fields = ('record_name', 'attachment_name', 'error')

    account_id = fields.Many2one('elaf.cloud.account', required=True, ondelete='cascade', index=True)
    provider = fields.Selection(related='account_id.provider')
    rule_id = fields.Many2one('elaf.cloud.rule', ondelete='set null', index=True)
    # The company of the account (multi-company rule): set for every job, never written directly.
    company_id = fields.Many2one('res.company', related='account_id.company_id', store=True, index=True)
    res_model = fields.Char(index=True)
    res_id = fields.Integer(index=True)
    record_name = fields.Char(exportable=False)
    attachment_id = fields.Many2one('ir.attachment', ondelete='set null', index=True)
    attachment_name = fields.Char(exportable=False)
    file_id = fields.Many2one('elaf.cloud.file', ondelete='set null', index=True)
    folder_id = fields.Many2one('elaf.cloud.folder', ondelete='set null', index=True)
    action = fields.Selection(JOB_ACTIONS, required=True)
    state = fields.Selection(JOB_STATES, default='pending', required=True, index=True)
    attempts = fields.Integer()
    next_try = fields.Datetime(default=fields.Datetime.now, index=True)
    error = fields.Char()
    created_by = fields.Many2one('res.users', default=lambda self: self.env.uid, ondelete='set null')
    done_at = fields.Datetime()
    key = fields.Char(index=True, help="Idempotency key: one pending job per key.")

    # ------------------------------------------------------------------ enqueue
    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            vals.pop('company_id', None)     # related to the account: never written through a job
        return super().create(vals_list)

    def write(self, vals):
        if 'company_id' in vals:
            vals = dict(vals)
            vals.pop('company_id')
        return super().write(vals)

    @api.model
    def _elaf_enqueue(self, vals):
        """Create a pending job unless one with the same key is already pending (then it is simply
        made due now). sudo: jobs are internal transport records."""
        return self._elaf_enqueue_many([vals])

    @api.model
    def _elaf_enqueue_many(self, vals_list):
        """Batch form of :meth:`_elaf_enqueue`: one search for the pending keys, one create."""
        Job = self.sudo()
        vals_list = [dict(v) for v in vals_list]
        keys = [v['key'] for v in vals_list if v.get('key')]
        existing = {}
        if keys:
            for job in Job.search([('key', 'in', keys), ('state', '=', 'pending')]):
                existing.setdefault(job.key, job)
        result = Job.browse()
        to_create, seen = [], set()
        now = fields.Datetime.now()
        for vals in vals_list:
            key = vals.get('key')
            vals.pop('company_id', None)
            if key and key in existing:
                job = existing[key]
                job.write({'next_try': now, 'account_id': vals.get('account_id') or job.account_id.id})
                result |= job
                continue
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            to_create.append(dict(vals, state='pending', next_try=now, created_by=self.env.uid))
        if to_create:
            result |= Job.create(to_create)
        return result

    # ------------------------------------------------------------------ manager actions
    def action_retry(self):
        check_manager(self.env)
        check_access(self, 'read')
        jobs = self.sudo().filtered(lambda j: j.state in ('failed', 'cancelled'))
        jobs.write({'state': 'pending', 'attempts': 0, 'next_try': fields.Datetime.now(), 'error': False})
        for job in jobs:
            self.env['elaf.cloud.log']._elaf_log(dict(job._elaf_log_vals(), event='retry',
                                                      message=_("Retry requested.")))
        if jobs:
            trigger_cron(self.env.ref('elaf_cloud_docs_lite.cron_cloud_queue'))
        return True

    def action_cancel(self):
        check_manager(self.env)
        check_access(self, 'read')
        self.sudo().filtered(lambda j: j.state in ('pending', 'failed')).write({'state': 'cancelled'})
        return True

    # ------------------------------------------------------------------ consumer
    @api.model
    def _cron_process_queue(self):
        self._elaf_run_queue()

    @api.model
    def _elaf_batch_size(self):
        try:
            value = int(self.env['ir.config_parameter'].sudo().get_param(BATCH_PARAM) or DEFAULT_BATCH)
        except ValueError:
            value = DEFAULT_BATCH
        return max(1, min(value, 500))

    @api.model
    def _elaf_budget_seconds(self):
        try:
            value = int(self.env['ir.config_parameter'].sudo().get_param(BUDGET_PARAM) or DEFAULT_BUDGET)
        except ValueError:
            value = DEFAULT_BUDGET
        return max(5, value)

    @api.model
    def _elaf_commit(self):
        if not in_test_mode():
            self.env.cr.commit()

    @api.model
    def _elaf_rollback(self):
        if not in_test_mode():
            self.env.cr.rollback()

    @api.model
    def _elaf_lock_account(self, account_id):
        """Take the account row lock, or return False when another worker holds it.

        ``FOR NO KEY UPDATE``: serialises the workers like ``FOR UPDATE`` but does not conflict
        with the ``FOR KEY SHARE`` lock of a foreign key check, so the log lines written on their
        own cursor (they reference the account) never wait for this transaction."""
        self.env['elaf.cloud.account'].flush()
        self.env.cr.execute("SELECT id FROM elaf_cloud_account WHERE id = %s FOR NO KEY UPDATE SKIP LOCKED",
                            (account_id,))
        return bool(self.env.cr.fetchone())

    @api.model
    def _elaf_runnable_accounts(self, account_ids=None):
        domain = [('active', '=', True), ('state', '=', 'connected')]
        if account_ids:
            domain.append(('id', 'in', list(account_ids)))
        return self.env['elaf.cloud.account'].sudo().search(domain)

    @api.model
    def _elaf_run_queue(self, account_ids=None, limit=None):
        """Process due jobs, account by account. Returns the number of jobs processed.

        Each job is committed on its own (outside tests); after each commit the account lock is
        taken again, and the batch stops when another worker took it or the time budget is spent."""
        limit = limit or self._elaf_batch_size()
        budget = self._elaf_budget_seconds()
        started = time.time()
        done = 0
        for account in self._elaf_runnable_accounts(account_ids):
            if not self._elaf_lock_account(account.id):
                continue
            # Messages stored by the queue are written in the language of the account's company.
            lang = account.company_id.partner_id.lang or self.env.lang
            Job = self.with_context(lang=lang)
            account = account.with_context(lang=lang)
            Job._elaf_pre_batch(account)
            if not self._elaf_lock_account(account.id):
                continue
            job_ids = Job.sudo().search([('account_id', '=', account.id), ('state', '=', 'pending'),
                                         ('next_try', '<=', fields.Datetime.now())], order='id', limit=limit).ids
            for job_id in job_ids:
                job = Job.sudo().browse(job_id)
                try:
                    claimed = job._elaf_claim()
                    self._elaf_commit()
                    # The commit released the account lock: take it again before any network call.
                    if not self._elaf_lock_account(account.id):
                        if claimed:
                            job._elaf_unclaim()
                            self._elaf_commit()
                        break
                    if not claimed:
                        continue
                    job._elaf_process_one()
                    self._elaf_commit()
                except psycopg2.Error:
                    if in_test_mode():
                        raise
                    # A concurrent change of this job (serialisation failure): retried next run.
                    _logger.info("Cloud job %s: concurrent update, retried later", job_id, exc_info=True)
                    self._elaf_rollback()
                    break
                done += 1
                if time.time() - started > budget or not self._elaf_lock_account(account.id):
                    break
                account.flush(['state'], account)
                account.invalidate_cache(['state'], account.ids)
                if account.state != 'connected':
                    break
            if self._elaf_lock_account(account.id):
                account.sudo().write({'last_sync': fields.Datetime.now()})
            self._elaf_commit()
            if time.time() - started > budget:
                break
        return done

    @api.model
    def _elaf_pre_batch(self, account):
        """Folder scan and two-way detection of one account. Any error is contained: the jobs of
        this account and the other accounts still run."""
        try:
            with self.env.cr.savepoint():
                self._elaf_scan_folders(account)
                self._elaf_before_batch(account)
        except CloudError as exc:
            self._elaf_account_error(account, exc)
        except psycopg2.Error:
            raise
        except Exception as exc:  # noqa: BLE001 - one broken record or answer never stops the queue
            _logger.exception("Cloud account %s: folder scan failed", account.id)
            self.env['elaf.cloud.log']._elaf_log({
                'account_id': account.id, 'event': 'error',
                'message': _("Folder scan failed (%s); the queue goes on.", type(exc).__name__)})
        self._elaf_commit()

    def _elaf_claim(self):
        """Claim a due job for this worker (the caller commits before any network call): re-read
        it (a job cancelled meanwhile is skipped), count the attempt and set a lease. A job whose
        worker was killed is retried after the lease and ends as Failed after MAX_ATTEMPTS."""
        self.ensure_one()
        self.flush()
        self.env.cr.execute("SELECT state, next_try, attempts FROM elaf_cloud_job WHERE id = %s "
                            "FOR NO KEY UPDATE SKIP LOCKED", (self.id,))
        row = self.env.cr.fetchone()
        self.invalidate_cache(ids=self.ids)
        now = fields.Datetime.now()
        if not row or row[0] != 'pending' or (row[1] and row[1] > now):
            return False
        attempts = row[2] or 0
        if attempts >= MAX_ATTEMPTS:
            message = _("Interrupted %s times (the server stopped the worker): not tried again. "
                                 "Use Retry once the cause is fixed.", attempts)
            self.write({'state': 'failed', 'error': message, 'done_at': now})
            if self.file_id and self.action == 'upload':
                self.file_id.write({'state': 'error', 'last_error': message})
            self.env['elaf.cloud.log']._elaf_log(dict(self._elaf_log_vals(), event='failed', message=message))
            return False
        self.write({'attempts': attempts + 1, 'next_try': now + timedelta(minutes=LEASE_MINUTES)})
        return True

    def _elaf_unclaim(self):
        self.ensure_one()
        self.write({'attempts': max(0, self.attempts - 1), 'next_try': fields.Datetime.now()})

    @api.model
    def _elaf_before_batch(self, account):
        """Hook (Pro: poll the cloud for changes of two-way rules)."""
        return True

    @api.model
    def _elaf_account_error(self, account, exc):
        if exc.kind == 'auth':
            account._elaf_mark_error(account._elaf_auth_message(exc))
            self.env['elaf.cloud.log']._elaf_log({'account_id': account.id, 'event': 'error',
                                                  'message': account._elaf_auth_message(exc)})

    def _elaf_log_vals(self):
        self.ensure_one()
        return {
            'account_id': self.account_id.id, 'rule_ref': self.rule_id.id or 0, 'job_ref': self.id,
            'res_model': self.res_model, 'res_id': self.res_id,
            'file_name': self.attachment_name or (self.file_id.name if self.file_id else False)
            or (self.folder_id.path if self.folder_id else False),
            'user_id': self.created_by.id or self.env.uid,
        }

    def _elaf_process_one(self):
        """Run one job in its own savepoint; record the outcome."""
        self.ensure_one()
        # Tokens refreshed during the job are kept even when the job's savepoint is rolled back.
        sink = {}
        job = self.sudo().with_context(elaf_cloud_token_sink=sink)
        Log = self.env['elaf.cloud.log']
        try:
            try:
                with self.env.cr.savepoint():
                    event, message = job._elaf_execute()
            finally:
                job._elaf_keep_tokens(sink)
            job.write({'state': 'done', 'done_at': fields.Datetime.now(), 'error': False})
            Log._elaf_log(dict(job._elaf_log_vals(), event=event, message=message))
        except JobOutcome as outcome:
            vals = {'state': outcome.state, 'error': outcome.message if outcome.state not in ('done', 'pending')
                    else False}
            if outcome.state != 'pending':
                vals['done_at'] = fields.Datetime.now()
            else:
                # Handed over (not an attempt of this job).
                vals['attempts'] = max(0, job.attempts - 1)
            vals.update(outcome.vals)
            job.write(vals)
            job._elaf_fill_meta()
            job._elaf_after_outcome(outcome)
            Log._elaf_log(dict(job._elaf_log_vals(), event=outcome.event, message=outcome.message))
        except LocalFileMissing:
            job._elaf_fill_meta()
            job._elaf_fail(CloudError('server', _(
                "The file of this attachment cannot be read from the Odoo file store right now (missing or "
                "unavailable): nothing was sent, it is tried again later.")))
        except CloudError as exc:
            job._elaf_fill_meta()
            job._elaf_fail(exc)
        except (UserError, ValidationError, AccessError) as exc:
            job._elaf_fail(CloudError('bad_request', str(exc.args[0] if exc.args else exc)))
        except psycopg2.Error:
            raise
        except Exception as exc:  # noqa: BLE001 - one broken job never stops the queue
            _logger.exception("Cloud job %s failed unexpectedly", job.id)
            job._elaf_fail(CloudError('server', _("Unexpected error (%s).", type(exc).__name__)))

    def _elaf_keep_tokens(self, sink):
        """Store again the tokens refreshed during a job whose savepoint was rolled back."""
        Account = self.env['elaf.cloud.account'].sudo().with_context(elaf_cloud_token_sink=None)
        for account_id, tokens in list(sink.items()):
            account = Account.browse(account_id).exists()
            if account and self.env['elaf.cloud.secret']._elaf_get(account, 'access_token') != tokens['access_token']:
                account._elaf_store_tokens(tokens)
        sink.clear()

    def _elaf_fill_meta(self):
        """Names shown in the queue (set outside the job's savepoint)."""
        att = self.attachment_id.sudo()
        if att.exists() and not self.attachment_name:
            self.write({'attachment_name': att.name, 'res_model': att.res_model, 'res_id': att.res_id,
                        'record_name': self._elaf_record_name(att.res_model, att.res_id) if att.res_model else False})

    def _elaf_after_outcome(self, outcome):
        """Mirror the outcome on the file row (outside the rolled-back savepoint)."""
        if outcome.state == 'needs_pro' and self.attachment_id:
            self._elaf_file_row(self.account_id, self.attachment_id, create=True).write({'state': 'needs_pro'})
        if outcome.file_vals:
            file = self.file_id
            if not file and self.attachment_id:
                file = self._elaf_file_row(self.account_id, self.attachment_id)
            if file:
                file.write(outcome.file_vals)

    def _elaf_fail(self, exc):
        """Record a failure. The attempt was already counted when the job was claimed."""
        self.ensure_one()
        account = self.account_id
        message = redact(exc.message, account._elaf_secret_values())[:500]
        if exc.kind == 'auth':
            # Waiting for the account to be reconnected: not an attempt of the job.
            self.write({'state': 'pending', 'error': message, 'attempts': max(0, self.attempts - 1),
                        'next_try': fields.Datetime.now() + timedelta(hours=1)})
            self._elaf_account_error(account, exc)
            return
        attempts = max(1, self.attempts)
        if exc.transient and attempts < MAX_ATTEMPTS:
            delay = exc.retry_after or min(300 * 2 ** (attempts - 1), 6 * 3600)
            self.write({'state': 'pending', 'attempts': attempts, 'error': message,
                        'next_try': fields.Datetime.now() + timedelta(seconds=delay)})
            event = 'retry'
        else:
            self.write({'state': 'failed', 'attempts': attempts, 'error': message})
            event = 'failed'
            if self.file_id and self.action == 'upload':
                self.file_id.write({'state': 'error', 'last_error': message})
        self.env['elaf.cloud.log']._elaf_log(dict(self._elaf_log_vals(), event=event, message=message))

    def _elaf_execute(self):
        method = getattr(self, '_elaf_do_%s' % self.action, None)
        if not method:
            raise JobOutcome('cancelled', 'skipped', _("This action needs the Pro edition."))
        return method()

    # ------------------------------------------------------------------ helpers
    @api.model
    def _elaf_file_row(self, account, att, create=False):
        File = self.env['elaf.cloud.file'].sudo()
        row = File.search([('attachment_id', '=', att.id), ('account_id', '=', account.id)], limit=1)
        if not row and create:
            row = File.create({'attachment_id': att.id, 'account_id': account.id, 'res_model': att.res_model,
                               'res_id': att.res_id, 'name': att.name, 'state': 'pending'})
        return row

    @api.model
    def _elaf_record_name(self, res_model, res_id):
        try:
            return self.env[res_model].sudo().browse(res_id).display_name
        except Exception:  # noqa: BLE001
            return False

    @api.model
    def _elaf_cloud_id_taken(self, account, cloud_id, att=None, file=None):
        """True when another live sync row already maps ``cloud_id`` (one cloud object, one row)."""
        domain = [('account_id', '=', account.id), ('cloud_id', '=', cloud_id), ('state', 'in', LIVE_FILE_STATES)]
        if att:
            domain.append(('attachment_id', '!=', att.id))
        if file:
            domain.append(('id', '!=', file.id))
        return bool(self.env['elaf.cloud.file'].sudo().search_count(domain))

    def _elaf_folder_target(self, rule, record):
        """The folder path of a record (Pro: archived records may go to an "Archived" folder)."""
        return rule._elaf_folder_parts(record)

    def _elaf_check_folder_owner(self, rule, folder, cloud_id):
        """A record folder of a per-record template ({id}) belongs to that record only: refuse a
        cloud folder already used by another record's folder row."""
        Folder = self.env['elaf.cloud.folder'].sudo()
        clash = Folder.search([('account_id', '=', rule.account_id.id), ('cloud_id', '=', cloud_id),
                               ('id', 'not in', folder.ids), ('state', 'in', ('active', 'archived'))])
        if clash and (rule._elaf_has_id_folder()
                      or any(not c.rule_id or c.rule_id._elaf_has_id_folder() for c in clash)):
            raise CloudError('conflict', _(
                "The cloud folder “%s” already belongs to another record: nothing was stored. Rename this "
                "record so that its folder name differs.", clash[0].path))

    def _elaf_record_folder(self, rule, res_model, res_id, adapter):
        """The cloud folder of a record, created on first use."""
        Folder = self.env['elaf.cloud.folder'].sudo()
        account = rule.account_id
        folder = Folder.search([('account_id', '=', account.id), ('res_model', '=', res_model),
                                ('res_id', '=', res_id)], limit=1)
        if folder and folder.cloud_id and folder.state in ('active', 'archived'):
            if folder.rule_id != rule:
                folder.rule_id = rule
            return folder
        record = self.env[res_model].sudo().with_context(active_test=False).browse(res_id)
        parts = self._elaf_folder_target(rule, record)
        meta = adapter.ensure_folder(parts)
        self._elaf_check_folder_owner(rule, folder, meta['id'])
        vals = {
            'account_id': account.id, 'rule_id': rule.id, 'res_model': res_model, 'res_id': res_id,
            'record_name': record.display_name, 'cloud_id': meta['id'], 'path': '/'.join(parts),
            'name': parts[-1] if parts else '', 'web_url': adapter.web_url(meta, is_folder=True) or False,
            'state': 'active', 'record_write_date': record.write_date, 'checked_at': fields.Datetime.now(),
        }
        if folder:
            folder.write(vals)
        else:
            folder = Folder.create(vals)
        self.env['elaf.cloud.log']._elaf_log({'account_id': account.id, 'rule_ref': rule.id, 'job_ref': self.id,
                                              'res_model': res_model, 'res_id': res_id, 'event': 'folder',
                                              'file_name': folder.path,
                                              'message': _("Record folder ready.")})
        return folder

    @api.model
    def _elaf_same_content(self, meta, size, opener, adapter):
        """True when a cloud file has the size (and the checksum, when comparable) of a local file."""
        if not meta or int(meta.get('size') or 0) != int(size):
            return False
        cloud = meta.get('checksum')
        if cloud:
            local = adapter.local_checksum(opener, size)
            if local and local.split(':')[0] == cloud.split(':')[0]:
                return local == cloud
        return True

    @api.model
    def _elaf_verify(self, meta, size, opener, adapter):
        """Verify a finished upload: size, and checksum where the provider returns one."""
        if int(meta.get('size') or 0) != int(size):
            raise CloudError('server', _("The stored file has %(stored)s bytes instead of %(sent)s.",
                                                  stored=meta.get('size'), sent=size))
        cloud = meta.get('checksum')
        if cloud:
            local = adapter.local_checksum(opener, size)
            if local and local.split(':')[0] == cloud.split(':')[0]:
                if local != cloud:
                    raise CloudError('server', _("The checksum of the stored file does not match."))
                return 'checksum'
        return 'size'

    def _elaf_local_content(self, att):
        """(opener, size) of the Odoo copy, checked against the attachment's own SHA-1 and size: a
        file that cannot be read completely is never sent (nor recorded as synced)."""
        opener, size = attachment_opener(att)
        if (att.checksum and local_sha1(opener) != att.checksum) or (att.file_size and size != att.file_size):
            raise LocalFileMissing('server', 'content does not match the attachment checksum')
        return opener, size

    # ------------------------------------------------------------------ upload
    def _elaf_do_upload(self):
        _ = env_gettext(self.env)
        att = self.attachment_id.sudo()
        if not att.exists():
            raise JobOutcome('cancelled', 'skipped', _("The attachment no longer exists."))
        if att.res_field or not att.res_model or not att.res_id:
            raise JobOutcome('cancelled', 'skipped', _("Only attachments of a record are synced."))
        Rule = self.env['elaf.cloud.rule']
        rule = Rule._elaf_rule_for(att.res_model, att.res_id)
        if not rule:
            raise JobOutcome('cancelled', 'skipped', _("No active rule matches this record."))
        if rule.account_id != self.account_id:
            # Another account handles this record: hand the job over (processed in its own batch).
            raise JobOutcome('pending', 'skipped', _("Handed over to account %s.", rule.account_id.name),
                             vals={'account_id': rule.account_id.id, 'rule_id': rule.id,
                                   'next_try': fields.Datetime.now()})
        account = rule.account_id
        self.write({'rule_id': rule.id, 'res_model': att.res_model,
                    'res_id': att.res_id, 'attachment_name': att.name,
                    'record_name': self._elaf_record_name(att.res_model, att.res_id)})
        file = self._elaf_file_row(account, att)
        if att.type != 'binary':
            if not (file and file.cloud_id):
                raise JobOutcome('cancelled', 'skipped', _("Links are not files: nothing to upload."))
            if file.state not in ('synced', 'cloud_only', 'error'):
                # A cloud-only link whose cloud file is gone: Odoo has no content to send.
                raise self._elaf_missing_outcome()
        adapter = account._elaf_adapter()
        folder = self._elaf_record_folder(rule, att.res_model, att.res_id, adapter)
        name = sanitize(att.name or 'file', account.provider)
        if file and file.cloud_id and file.state not in ('needs_pro', 'deleted_cloud', 'local_deleted'):
            return self._elaf_update_existing(file, att, folder, name, adapter, rule)
        return self._elaf_upload_new(file, att, folder, name, adapter, rule)

    def _elaf_missing_outcome(self):
        message = _("The cloud copy of this cloud-only file is missing (deleted or in the provider's "
                             "trash): Odoo has no other copy. Restore it in the cloud, then use Retry.")
        return JobOutcome('failed', 'failed', message, file_vals={'state': 'error', 'last_error': message})

    def _elaf_upload_new(self, file, att, folder, name, adapter, rule):
        _ = env_gettext(self.env)
        if att.type != 'binary':
            raise self._elaf_missing_outcome()
        account = rule.account_id
        opener, size = self._elaf_local_content(att)
        if not file or not file.counted:
            if not self.env['elaf.cloud.usage']._elaf_consume(USAGE_FILES):
                raise JobOutcome('needs_pro', 'needs_pro', _(
                    "The Lite edition syncs up to 200 files in total. This file is queued until Pro is installed. "
                    "Files already synced stay available."))
            counted = True
        else:
            counted = file.counted
        meta = None
        try:
            meta = self._elaf_find_or_upload(folder, name, opener, size, att, adapter)
        except CloudError as exc:
            if exc.kind != 'not_found':
                raise
            # The record folder was deleted in the cloud: create it again, once.
            folder.write({'cloud_id': False})
            folder = self._elaf_record_folder(rule, att.res_model, att.res_id, adapter)
            meta = self._elaf_find_or_upload(folder, name, opener, size, att, adapter)
        verified = self._elaf_verify(meta, size, opener, adapter)
        file = file or self._elaf_file_row(account, att, create=True)
        file.write({
            'name': meta.get('name') or name, 'source_name': att.name, 'cloud_id': meta['id'], 'rule_id': rule.id,
            'folder_id': folder.id, 'res_model': att.res_model, 'res_id': att.res_id,
            'record_name': folder.record_name, 'size': size, 'local_checksum': att.checksum,
            'cloud_checksum': meta.get('checksum'), 'cloud_revision': meta.get('revision'),
            'web_url': adapter.web_url(meta) or False, 'mimetype': att.mimetype,
            'state': 'synced', 'counted': counted, 'last_sync': fields.Datetime.now(), 'last_error': False,
            'verified': verified,
        })
        att.with_context(elaf_cloud_no_enqueue=True).write({'elaf_cloud_file_id': file.id})
        self.write({'file_id': file.id})
        self._elaf_after_upload(file, att, rule, adapter, opener, size, verified)
        return 'uploaded', _("Uploaded to %s.", folder.path)

    def _elaf_free_name(self, folder, name, att, adapter, own_id=None):
        """``name`` when it is free in the folder (or already ours), else its "(attachment id)"
        alternative: a rename never lands on another file."""
        existing = adapter.find(folder.cloud_id, name)
        if not existing or existing['id'] == own_id:
            return name
        name = alternative_name(name, att.id, adapter.code)
        existing = adapter.find(folder.cloud_id, name)
        if existing and existing['id'] != own_id:
            raise CloudError('conflict', _("Another file already uses the name “%s” in this folder.", name))
        return name

    def _elaf_find_or_upload(self, folder, name, opener, size, att, adapter):
        """Idempotent upload: reuse a file already there with the same content (a retried job), but
        never an object that another sync row already maps (one cloud object, one attachment)."""
        account = folder.account_id
        existing = adapter.find(folder.cloud_id, name)
        if existing:
            if self._elaf_same_content(existing, size, opener, adapter) and \
                    not self._elaf_cloud_id_taken(account, existing['id'], att):
                return existing
            name = alternative_name(name, att.id, adapter.code)
            existing = adapter.find(folder.cloud_id, name)
            if existing and self._elaf_cloud_id_taken(account, existing['id'], att):
                raise CloudError('conflict', _("Another file already uses the name “%s” in this folder.",
                                                        name))
            if existing and self._elaf_same_content(existing, size, opener, adapter):
                return existing
            if existing:
                return adapter.upload(folder.cloud_id, name, opener, size, att.mimetype, file_id=existing['id'])
        return adapter.upload(folder.cloud_id, name, opener, size, att.mimetype)

    def _elaf_name_changed(self, file, att, name):
        """True when the attachment was renamed in Odoo since the last sync (the cloud name may be a
        "(attachment id)" alternative chosen at upload: that is not a change)."""
        if file.source_name:
            return file.source_name != att.name
        return (file.name or '') not in (name, alternative_name(name, att.id, file.account_id.provider))

    def _elaf_update_existing(self, file, att, folder, name, adapter, rule):
        _ = env_gettext(self.env)
        meta = adapter.stat(file.cloud_id)
        if not meta:
            if att.type != 'binary':
                raise self._elaf_missing_outcome()
            # Deleted in the cloud meanwhile: upload it again (already counted, never twice).
            file.write({'cloud_id': False, 'state': 'pending'})
            return self._elaf_upload_new(file, att, folder, name, adapter, rule)
        local_changed = att.type == 'binary' and att.checksum != file.local_checksum
        cloud_changed = bool(file.cloud_revision) and meta.get('revision') != file.cloud_revision
        moved = file.folder_id != folder or (meta.get('parent_id') and folder.cloud_id
                                              and meta['parent_id'] != folder.cloud_id and adapter.code != 's3')
        renamed = self._elaf_name_changed(file, att, name)
        if local_changed and cloud_changed:
            return self._elaf_keep_both(file, att, folder, name, adapter, rule, meta)
        # Keep the cloud name unless the attachment was renamed in Odoo.
        target = meta.get('name') or file.name or name
        if renamed or moved:
            target = self._elaf_free_name(folder, name if renamed else target, att, adapter, own_id=file.cloud_id)
        events = []
        vals = {'folder_id': folder.id, 'rule_id': rule.id, 'last_error': False, 'source_name': att.name}
        if moved:
            meta = adapter.move(file.cloud_id, folder.cloud_id, target)
            events.append('moved')
        elif renamed and target != meta.get('name'):
            meta = adapter.rename(file.cloud_id, target)
            events.append('renamed')
        if local_changed:
            opener, size = self._elaf_local_content(att)
            meta = adapter.upload(folder.cloud_id, target, opener, size, att.mimetype,
                                  file_id=meta.get('id') or file.cloud_id)
            vals['verified'] = self._elaf_verify(meta, size, opener, adapter)
            vals.update(size=size, local_checksum=att.checksum, mimetype=att.mimetype)
            events.append('updated')
        if not events:
            fix = {'source_name': att.name} if file.source_name != att.name else {}
            if file.state == 'error':
                fix.update(state='synced', last_error=False)
            if fix:
                file.write(fix)
            return 'skipped', _("Already up to date.")
        if meta.get('id') and meta['id'] != file.cloud_id:
            vals['cloud_id'] = meta['id']
        vals.update(name=meta.get('name') or target, cloud_checksum=meta.get('checksum') or file.cloud_checksum,
                    cloud_revision=meta.get('revision') or file.cloud_revision,
                    web_url=adapter.web_url(meta) or file.web_url, last_sync=fields.Datetime.now())
        if file.state not in ('cloud_only',):
            vals['state'] = 'synced'
        file.write(vals)
        if local_changed:
            opener, size = self._elaf_local_content(att)
            self._elaf_after_upload(file, att, rule, adapter, opener, size, vals.get('verified'))
        event = 'updated' if 'updated' in events else events[0]
        labels = dict(self.env['elaf.cloud.log']._fields['event']._description_selection(self.env))
        return event, _("%(what)s in %(folder)s.", what=labels.get(event, event), folder=folder.path)

    def _elaf_keep_both(self, file, att, folder, name, adapter, rule, meta):
        """Both sides changed since the last sync: rename the cloud version with a "(cloud copy
        <date>)" suffix, then upload the Odoo version under the original name. Nothing is lost."""
        _ = env_gettext(self.env)
        opener, size = self._elaf_local_content(att)
        stamp = fields.Date.context_today(self).isoformat()
        copy_name = suffixed(meta.get('name') or name, 'cloud copy %s' % stamp, adapter.code)
        copy_name = self._elaf_free_name(folder, copy_name, att, adapter, own_id=file.cloud_id)
        adapter.rename(file.cloud_id, copy_name)
        new_meta = self._elaf_find_or_upload(folder, name, opener, size, att, adapter)
        verified = self._elaf_verify(new_meta, size, opener, adapter)
        file.write({
            'cloud_id': new_meta['id'], 'name': new_meta.get('name') or name, 'source_name': att.name, 'size': size,
            'local_checksum': att.checksum, 'cloud_checksum': new_meta.get('checksum'),
            'cloud_revision': new_meta.get('revision'), 'web_url': adapter.web_url(new_meta) or False,
            'state': 'synced', 'last_sync': fields.Datetime.now(), 'has_conflict': True, 'verified': verified,
            'conflict_note': _("Cloud version kept as “%s”.", copy_name),
        })
        return 'conflict', _("Changed in Odoo and in the cloud: the cloud version was kept as “%s”.", copy_name)

    def _elaf_after_upload(self, file, att, rule, adapter, opener, size, verified):
        """Hook (Pro: cloud-only storage replaces the Odoo copy after a verified upload)."""
        return True

    # ------------------------------------------------------------------ folders
    def _elaf_do_rename(self):
        """Put a record folder where its rule says (record renamed, archived or restored)."""
        _ = env_gettext(self.env)
        folder = self.folder_id.sudo()
        if not folder.exists() or not folder.cloud_id:
            raise JobOutcome('cancelled', 'skipped', _("The folder no longer exists."))
        rule = folder.rule_id
        record = self.env[folder.res_model].sudo().with_context(active_test=False).browse(folder.res_id).exists()
        if not rule or not record:
            raise JobOutcome('cancelled', 'skipped', _("The rule or the record no longer exists."))
        adapter = folder.account_id._elaf_adapter()
        parts = self._elaf_folder_target(rule, record)
        new_path = '/'.join(parts)
        if new_path == folder.path:
            folder.write({'record_write_date': record.write_date})
            return 'skipped', _("The folder is already up to date.")
        old_id = folder.cloud_id
        shared = bool(folder._elaf_shared_with())
        if shared:
            # A folder shared by several records (template without {id}) is never moved for one of
            # them: this record now uses the folder its template gives; its files follow on update.
            meta = adapter.ensure_folder(parts)
            self._elaf_check_folder_owner(rule, folder, meta['id'])
            event = 'moved'
        else:
            old_parts = (folder.path or '').split('/')
            if old_parts[:-1] == parts[:-1]:
                meta = adapter.rename(folder.cloud_id, parts[-1])
                event = 'renamed'
            else:
                parent = adapter.ensure_folder(parts[:-1]) if len(parts) > 1 else {'id': adapter.root_id()}
                meta = adapter.move(folder.cloud_id, parent['id'], parts[-1])
                event = 'moved'
        folder.write({'path': new_path, 'name': parts[-1], 'cloud_id': meta.get('id') or folder.cloud_id,
                      'record_name': record.display_name, 'record_write_date': record.write_date,
                      'web_url': adapter.web_url(meta, is_folder=True) or folder.web_url,
                      'state': self._elaf_folder_state(folder, rule, record)})
        if not shared:
            self._elaf_after_folder_move(folder, old_id, adapter)
        return event, _("Folder now “%s”.", new_path)

    def _elaf_folder_state(self, folder, rule, record):
        """State of a folder after it was put in place (Pro: archived records)."""
        return 'active'

    def _elaf_after_folder_move(self, folder, old_id, adapter):
        """Hook: providers whose file ids contain the folder path (Pro: S3 keys) update them."""
        return True

    def _elaf_do_delete(self):
        """Move the cloud copy of a deleted attachment to the provider's trash."""
        _ = env_gettext(self.env)
        file = self.file_id.sudo()
        if not file.exists() or not file.cloud_id:
            raise JobOutcome('cancelled', 'skipped', _("Nothing to remove in the cloud."))
        if self._elaf_cloud_id_taken(file.account_id, file.cloud_id, file=file):
            # Another attachment maps the same cloud object: deleting it would remove its copy.
            file.write({'state': 'local_deleted', 'last_sync': fields.Datetime.now()})
            return 'skipped', _("The cloud file is also used by another attachment: it is kept.")
        adapter = file.account_id._elaf_adapter()
        adapter.delete(file.cloud_id, trash=True)
        file.write({'state': 'local_deleted', 'last_sync': fields.Datetime.now()})
        return 'trashed', _("Moved to the provider's trash.")

    # ------------------------------------------------------------------ folder scan (debounced)
    @api.model
    def _elaf_scan_folders(self, account):
        """Detect renamed, archived and deleted records of synced folders and enqueue the folder
        jobs. Runs before each batch: several edits between two runs give one rename (debounce)."""
        Folder = self.env['elaf.cloud.folder'].sudo()
        folders = search_nulls_first(Folder, [('account_id', '=', account.id), ('state', 'in', ('active', 'archived')),
                                              ('cloud_id', '!=', False), ('rule_id', '!=', False)],
                                     'checked_at', limit=SCAN_LIMIT)
        by_model = {}
        for folder in folders:
            by_model.setdefault(folder.res_model, []).append(folder.id)
        now = fields.Datetime.now()
        for res_model, folder_ids in by_model.items():
            group = Folder.browse(folder_ids)
            if res_model not in self.env:
                continue
            records = self.env[res_model].sudo().with_context(active_test=False).browse(group.mapped('res_id')).exists()
            existing = {r.id: r for r in records}
            for folder in group:
                record = existing.get(folder.res_id)
                if not record:
                    self._elaf_on_record_deleted(folder)
                    continue
                if folder.record_write_date and record.write_date and record.write_date <= folder.record_write_date:
                    folder.write({'checked_at': now})
                    continue
                expected = '/'.join(self._elaf_folder_target(folder.rule_id, record))
                if expected != folder.path:
                    self._elaf_enqueue({'account_id': account.id, 'rule_id': folder.rule_id.id, 'action': 'rename',
                                        'folder_id': folder.id, 'res_model': res_model, 'res_id': folder.res_id,
                                        'record_name': record.display_name, 'key': 'folder:%s' % folder.id})
                folder.write({'checked_at': now, 'record_write_date': record.write_date})

    @api.model
    def _elaf_on_record_deleted(self, folder):
        """Default (Lite and Pro "keep"): the folder stays in the cloud; it is only noted."""
        folder.write({'state': 'orphan', 'checked_at': fields.Datetime.now()})
        self.env['elaf.cloud.log']._elaf_log({
            'account_id': folder.account_id.id, 'rule_ref': folder.rule_id.id, 'res_model': folder.res_model,
            'res_id': folder.res_id, 'file_name': folder.path, 'event': 'folder',
            'message': _("The record was deleted in Odoo; its cloud folder is kept."),
        })
