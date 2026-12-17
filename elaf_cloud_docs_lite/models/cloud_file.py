"""Sync state: record folders, synced files and the append-only log (spec §3, §4)."""
import logging
import threading

import odoo
from odoo import api, fields, models
from odoo.exceptions import UserError

from .cloud_edition import PROVIDERS
from .cloud_http import redact
from .cloud_compat import _, check_access

_logger = logging.getLogger(__name__)

FILE_STATES = [
    ('pending', 'Pending'),
    ('synced', 'Synced'),
    ('cloud_only', 'Cloud only'),
    ('needs_pro', 'Needs Pro'),
    ('error', 'Error'),
    ('deleted_cloud', 'Deleted in the cloud'),
    ('local_deleted', 'Deleted in Odoo'),
]
LOG_EVENTS = [
    ('uploaded', 'Uploaded'),
    ('updated', 'Updated'),
    ('renamed', 'Renamed'),
    ('moved', 'Moved'),
    ('trashed', 'Moved to trash'),
    ('pulled', 'Received from the cloud'),
    ('conflict', 'Conflict (both kept)'),
    ('needs_pro', 'Needs Pro (Lite limit)'),
    ('skipped', 'Skipped'),
    ('retry', 'Will retry'),
    ('failed', 'Failed'),
    ('folder', 'Folder'),
    ('cloud_deleted', 'Deleted in the cloud'),
    ('restored', 'Restored'),
    ('connected', 'Connected'),
    ('error', 'Account error'),
]


def in_test_mode():
    # Odoo 15 sets ``current_test`` for at_install tests only; post_install tests are recognised by
    # the test loader's ``testing`` flag on the thread (never set outside tests).
    return bool(getattr(odoo.modules.module, 'current_test', False)
                or getattr(threading.current_thread(), 'testing', False))


class ElafCloudFolder(models.Model):
    """The cloud folder of one record on one account."""
    _name = 'elaf.cloud.folder'
    _inherit = ['elaf.cloud.mask.mixin']
    _description = 'Cloud record folder'
    _order = 'id desc'
    _elaf_masked_fields = ('record_name', 'path', 'name')

    account_id = fields.Many2one('elaf.cloud.account', required=True, ondelete='cascade', index=True)
    rule_id = fields.Many2one('elaf.cloud.rule', ondelete='set null', index=True)
    company_id = fields.Many2one('res.company', related='account_id.company_id', store=True, index=True)
    res_model = fields.Char(required=True, index=True)
    res_id = fields.Integer(required=True, index=True)
    record_name = fields.Char(exportable=False)
    cloud_id = fields.Char(index=True)
    path = fields.Char(exportable=False)
    name = fields.Char(exportable=False)
    web_url = fields.Char()
    state = fields.Selection([('active', 'Active'), ('archived', 'Archived'), ('orphan', 'Record deleted, kept'),
                              ('moved_deleted', 'Record deleted, moved'), ('deleted', 'Deleted')],
                             default='active', required=True)
    record_write_date = fields.Datetime()
    checked_at = fields.Datetime()
    pulled_at = fields.Datetime()
    file_ids = fields.One2many('elaf.cloud.file', 'folder_id')

    _sql_constraints = [('record_uniq', 'unique(account_id, res_model, res_id)', 'One folder per record and account.')]

    def _elaf_shared_with(self, cloud_id=None):
        """Other live folder rows of the account using the same cloud folder (records sharing a
        folder because their rule's template has no {id})."""
        self.ensure_one()
        cloud_id = cloud_id or self.cloud_id
        if not cloud_id:
            return self.browse()
        return self.sudo().search([('account_id', '=', self.account_id.id), ('cloud_id', '=', cloud_id),
                                   ('id', '!=', self.id), ('state', 'in', ('active', 'archived'))])


class ElafCloudFile(models.Model):
    """One attachment stored on one cloud account."""
    _name = 'elaf.cloud.file'
    _inherit = ['elaf.cloud.mask.mixin']
    _description = 'Synced cloud file'
    _order = 'last_sync desc, id desc'
    _elaf_masked_fields = ('name', 'record_name', 'source_name', 'conflict_note', 'last_error')

    name = fields.Char(string='Cloud name', exportable=False)
    source_name = fields.Char(string='Attachment name at the last sync', readonly=True, exportable=False,
                              help="The cloud file is renamed only when the attachment is renamed in Odoo.")
    mimetype = fields.Char(string='Type', readonly=True,
                           help="Type of the content (kept when the Odoo copy is replaced by a link).")
    attachment_id = fields.Many2one('ir.attachment', ondelete='set null', index=True)
    account_id = fields.Many2one('elaf.cloud.account', required=True, ondelete='cascade', index=True)
    provider = fields.Selection(related='account_id.provider')
    rule_id = fields.Many2one('elaf.cloud.rule', ondelete='set null', index=True)
    folder_id = fields.Many2one('elaf.cloud.folder', ondelete='set null', index=True)
    company_id = fields.Many2one('res.company', related='account_id.company_id', store=True, index=True)
    res_model = fields.Char(index=True)
    res_id = fields.Integer(index=True)
    record_name = fields.Char(exportable=False)
    cloud_id = fields.Char(index=True)
    size = fields.Float(digits=(16, 0))
    local_checksum = fields.Char(help="Odoo checksum (SHA-1) of the content last sent or received.")
    cloud_checksum = fields.Char()
    cloud_revision = fields.Char()
    verified = fields.Selection([('checksum', 'Size and checksum'), ('size', 'Size'),
                                 ('download', 'Size and downloaded copy')], readonly=True)
    web_url = fields.Char()
    state = fields.Selection(FILE_STATES, default='pending', required=True, index=True)
    counted = fields.Boolean(help="Counted in the Lite allowance (once per file, never refunded).")
    has_conflict = fields.Boolean(index=True)
    conflict_note = fields.Char()
    last_sync = fields.Datetime()
    last_error = fields.Char()
    orig_res_model = fields.Char()
    orig_res_id = fields.Integer()

    _sql_constraints = [('attachment_account_uniq', 'unique(attachment_id, account_id)',
                         'An attachment is stored once per account.')]

    def init(self):
        # One cloud object is mapped by one live sync row only: deleting or replacing it for one
        # attachment can never remove another attachment's copy. (19.0: models.UniqueIndex; Odoo 15-17
        # has no partial unique constraint in the ORM.)
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS elaf_cloud_file_cloud_id_live_uniq ON elaf_cloud_file "
            "(account_id, cloud_id) WHERE cloud_id IS NOT NULL "
            "AND state IN ('pending', 'synced', 'cloud_only', 'needs_pro', 'error')")

    def _elaf_record_ref(self):
        self.ensure_one()
        return (self.orig_res_model or self.res_model), (self.orig_res_id or self.res_id)

    def action_open_record(self):
        self.ensure_one()
        model = self.orig_res_model or self.res_model
        rid = self.orig_res_id or self.res_id
        if not model or model not in self.env:
            raise UserError(_("The record no longer exists."))
        record = self.env[model].browse(rid).exists()
        if not record:
            raise UserError(_("The record no longer exists."))
        check_access(record, 'read')
        return {'type': 'ir.actions.act_window', 'res_model': model, 'res_id': rid, 'views': [(False, 'form')]}

    def action_open_cloud(self):
        self.ensure_one()
        if not self.web_url or not self.web_url.startswith('https://'):
            raise UserError(_("This file has no web address."))
        return {'type': 'ir.actions.act_url', 'url': self.web_url, 'target': 'new'}


class ElafCloudLog(models.Model):
    """Append-only log: one line per job outcome. No file content, no token. Nobody may change
    or delete a line (uninstalling the module drops the table)."""
    _name = 'elaf.cloud.log'
    _inherit = ['elaf.cloud.mask.mixin']
    _description = 'Cloud Documents log'
    _order = 'id desc'
    _rec_name = 'event'
    _elaf_masked_fields = ('file_name', 'message')

    account_id = fields.Many2one('elaf.cloud.account', ondelete='set null', index=True, readonly=True)
    provider = fields.Selection(PROVIDERS, readonly=True)
    company_id = fields.Many2one('res.company', ondelete='set null', index=True, readonly=True)
    rule_ref = fields.Integer(string='Rule ID', readonly=True)
    job_ref = fields.Integer(string='Job ID', readonly=True)
    res_model = fields.Char(readonly=True)
    res_id = fields.Integer(readonly=True)
    file_name = fields.Char(readonly=True, exportable=False)
    event = fields.Selection(LOG_EVENTS, required=True, readonly=True, index=True)
    message = fields.Char(readonly=True, exportable=False)
    user_id = fields.Many2one('res.users', string='Started by', ondelete='set null', readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        if not (self.env.su and self.env.context.get('elaf_cloud_log_internal')):
            raise UserError(_("The Cloud Documents log is written by the sync engine only."))
        return super().create(vals_list)

    def write(self, vals):
        raise UserError(_("The Cloud Documents log cannot be changed."))

    def unlink(self):
        raise UserError(_("The Cloud Documents log cannot be deleted."))

    @api.model
    def _elaf_log(self, vals):
        """Append one line on its own cursor (kept even if the job's transaction rolls back); in
        tests, on the test cursor. The queue locks the account row with ``FOR NO KEY UPDATE``, which
        lets this insert check its foreign key to the account without waiting for the queue."""
        vals = dict(vals)
        account = self.env['elaf.cloud.account'].sudo().browse(vals.get('account_id')).exists()
        if account:
            vals.setdefault('provider', account.provider)
            vals.setdefault('company_id', account.company_id.id)
            secrets = account._elaf_secret_values()
        else:
            vals.setdefault('company_id', self.env.company.id)
            secrets = []
        vals['message'] = redact(vals.get('message') or '', secrets)[:500] or False
        vals.setdefault('user_id', self.env.uid)
        if in_test_mode():
            return self.sudo().with_context(elaf_cloud_log_internal=True).create(vals)
        try:
            with self.env.registry.cursor() as cr:
                env = api.Environment(cr, odoo.SUPERUSER_ID, {'elaf_cloud_log_internal': True})
                env['elaf.cloud.log'].create(vals)
            return True
        except Exception:  # noqa: BLE001 - e.g. a row created in this uncommitted transaction
            _logger.debug("Cloud log on own cursor failed, written in the transaction", exc_info=True)
            return self.sudo().with_context(elaf_cloud_log_internal=True).create(vals)
