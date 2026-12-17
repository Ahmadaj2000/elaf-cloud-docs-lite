"""Attachment producers of the sync queue (spec §4): enqueue only, never a network call."""
from odoo import api, fields, models
from odoo.exceptions import AccessError
from .cloud_compat import _, filtered_access

SYNC_FIELDS = ('datas', 'raw', 'name', 'res_model', 'res_id', 'type', 'url')
# Values compared before and after a write: a write that changes none of them enqueues nothing.
WATCHED = ('name', 'res_model', 'res_id', 'type', 'url', 'checksum')
DETACHED_MODEL = 'elaf.cloud.file'


class IrAttachment(models.Model):
    _inherit = 'ir.attachment'

    elaf_cloud_file_id = fields.Many2one('elaf.cloud.file', string='Cloud file', ondelete='set null', copy=False,
                                         index='btree_not_null', readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            for vals in vals_list:
                vals.pop('elaf_cloud_file_id', None)
        records = super().create(vals_list)
        if not self.env.context.get('elaf_cloud_no_enqueue'):
            records._elaf_cloud_enqueue()
        return records

    def write(self, vals):
        if 'elaf_cloud_file_id' in vals and not self.env.su:
            vals = dict(vals)
            vals.pop('elaf_cloud_file_id')
        watch = not self.env.context.get('elaf_cloud_no_enqueue') and any(f in vals for f in SYNC_FIELDS)
        before = self._elaf_cloud_snapshot() if watch else {}
        res = super().write(vals)
        if watch and before:
            after = self._elaf_cloud_snapshot(self.browse(list(before)))
            changed = self.browse([att_id for att_id, values in before.items() if after.get(att_id) != values])
            changed._elaf_cloud_enqueue()
        return res

    def unlink(self):
        if not self.env.context.get('elaf_cloud_no_enqueue'):
            self._elaf_cloud_on_unlink()
        return super().unlink()

    def _elaf_cloud_snapshot(self, records=None):
        """{attachment id: watched values} of the attachments of models that have a rule (an
        unchanged write, e.g. a mass edit writing the same name, enqueues nothing)."""
        models_map = self.env['elaf.cloud.rule']._elaf_rule_models()
        if not models_map:
            return {}
        records = (self if records is None else records).sudo()
        return {att.id: tuple(att[f] for f in WATCHED) for att in records}

    def _elaf_cloud_enqueue(self):
        """One pending upload job per attachment of a model that has an active rule. sudo: the
        queue is internal; the user's own write already passed Odoo's access checks."""
        models_map = self.env['elaf.cloud.rule']._elaf_rule_models()
        if not models_map:
            return
        vals_list = []
        for att in self.sudo():
            if not att.res_model or not att.res_id or att.res_field or att.res_model not in models_map:
                continue
            if att.type != 'binary' and not att.elaf_cloud_file_id:
                continue
            vals_list.append({
                'account_id': models_map[att.res_model], 'action': 'upload', 'attachment_id': att.id,
                'attachment_name': att.name, 'res_model': att.res_model, 'res_id': att.res_id,
                'key': 'att:%s' % att.id,
            })
        if vals_list:
            self.env['elaf.cloud.job']._elaf_enqueue_many(vals_list)

    def _elaf_cloud_on_unlink(self):
        files = self.env['elaf.cloud.file'].sudo().search([('attachment_id', 'in', self.ids), ('cloud_id', '!=', False)])
        Job = self.env['elaf.cloud.job']
        to_trash = []
        for file in files:
            if file.rule_id.delete_cloud_copy:
                to_trash.append({
                    'account_id': file.account_id.id, 'rule_id': file.rule_id.id, 'action': 'delete',
                    'file_id': file.id, 'attachment_name': file.name, 'res_model': file.res_model,
                    'res_id': file.res_id, 'key': 'del:%s' % file.id,
                })
            else:
                file.write({'state': 'local_deleted'})
        if to_trash:
            Job._elaf_enqueue_many(to_trash)
        # Pending uploads of these attachments have nothing left to send.
        Job.sudo().search([('attachment_id', 'in', self.ids), ('state', '=', 'pending'),
                           ('action', '=', 'upload')]).write({'state': 'cancelled',
                                                              'error': _("Attachment deleted")})

    @api.model
    def check(self, mode, values=None):
        """An attachment detached after a deletion in the cloud ("Mirror cloud deletions") is linked
        to its sync row; it stays accessible only to users who may access the original record (not to
        every Cloud Documents manager). (19.0: ``_inaccessible_comodel_records``; Odoo 16/17 checks the
        records of attachments in ``check``.)"""
        if self.env.su:
            return super().check(mode, values)
        file_ids = set()
        rest = self
        if self:
            self.flush_model(['res_model', 'res_id', 'public'])
            self.env.cr.execute("SELECT id, res_id, public FROM ir_attachment WHERE id IN %s AND res_model = %s",
                                [tuple(self.ids), DETACHED_MODEL])
            detached = []
            for att_id, res_id, public in self.env.cr.fetchall():
                detached.append(att_id)
                if not (public and mode == 'read'):
                    file_ids.add(res_id or 0)
            rest = self - self.browse(detached)
        if values and values.get('res_model') == DETACHED_MODEL:
            file_ids.add(values.get('res_id') or 0)
            values = dict(values, res_model=False, res_id=False)
        result = super(IrAttachment, rest).check(mode, values)
        operation = 'read' if mode == 'read' else 'write'
        files = self.env[DETACHED_MODEL].sudo().browse([i for i in file_ids if i]).exists()
        for file_id in file_ids:
            file = files.browse(file_id) if file_id else files.browse()
            model, res_id = (file.orig_res_model, file.orig_res_id) if file and file in files else (False, 0)
            record = self.env[model].browse(res_id).exists() if model and res_id and model in self.env else None
            if not record or not filtered_access(record, operation):
                raise AccessError(_("Sorry, you are not allowed to access this document."))
        return result
