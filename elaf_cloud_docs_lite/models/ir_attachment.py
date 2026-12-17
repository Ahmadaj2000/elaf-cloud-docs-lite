"""Attachment producers of the sync queue (spec §4): enqueue only, never a network call."""
from odoo import api, fields, models
from odoo.exceptions import AccessError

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
                                                              'error': self.env._("Attachment deleted")})

    # Odoo 18 has no ir.attachment._inaccessible_comodel_records (19): the same rule is applied in
    # _check_access (check_access / has_access / _filtered_access), check() (create, write, unlink,
    # downloads) and _search.
    def _elaf_detached_forbidden(self, pairs, operation):
        """Attachment ids among ``pairs`` [(attachment id, sync row id)] detached after a deletion in the
        cloud ("Mirror cloud deletions") whose original record the current user may not access. Such an
        attachment is linked to its sync row; it stays accessible only to users who may access the
        original record (not to every Cloud Documents manager)."""
        if not pairs or self.env.su:
            return set()
        operation = 'write' if operation != 'read' else 'read'
        files = self.env[DETACHED_MODEL].sudo().browse({file_id for _att, file_id in pairs if file_id})
        existing = files.exists()
        allowed = {}
        forbidden = set()
        for att_id, file_id in pairs:
            if file_id not in allowed:
                file = files.browse(file_id)
                ok = False
                if file_id and file in existing:
                    model, res_id = file.orig_res_model, file.orig_res_id
                    if model and res_id and model in self.env:
                        record = self.env[model].browse(res_id).exists()
                        ok = bool(record and record._filtered_access(operation))
                allowed[file_id] = ok
            if not allowed[file_id]:
                forbidden.add(att_id)
        return forbidden

    def _elaf_detached_pairs(self, ids):
        if not ids:
            return []
        self.env['ir.attachment'].flush_model(['res_model', 'res_id'])
        self.env.cr.execute("SELECT id, res_id FROM ir_attachment WHERE res_model = %s AND id IN %s",
                            [DETACHED_MODEL, tuple(ids)])
        return self.env.cr.fetchall()

    def _check_access(self, operation):
        res = super()._check_access(operation)
        if self.env.su or not self._ids:
            return res
        done = set(res[0]._ids) if res else set()
        pairs = self._elaf_detached_pairs([i for i in self._ids if i and i not in done])
        forbidden_ids = self._elaf_detached_forbidden(pairs, operation)
        if not forbidden_ids:
            return res
        forbidden = self.browse(sorted(forbidden_ids | done))
        if res:
            return forbidden, res[1]

        def error_func():
            return AccessError(self.env._("Sorry, you are not allowed to access this document."))
        return forbidden, error_func

    @api.model
    def check(self, mode, values=None):
        res = super().check(mode, values=values)
        if self.env.su:
            return res
        pairs = self._elaf_detached_pairs([i for i in self._ids if i])
        if values and values.get('res_model') == DETACHED_MODEL and values.get('res_id'):
            pairs.append((0, values['res_id']))
        if self._elaf_detached_forbidden(pairs, mode):
            raise AccessError(self.env._("Sorry, you are not allowed to access this document."))
        return res

    @api.model
    def _search(self, domain, offset=0, limit=None, order=None):
        query = super()._search(domain, offset, limit, order)
        if self.env.su:
            return query
        ids = list(query)
        pairs = self._elaf_detached_pairs(ids)
        forbidden = self._elaf_detached_forbidden(pairs, 'read')
        if not forbidden:
            return query
        return self.browse([i for i in ids if i not in forbidden])._as_query(order)
