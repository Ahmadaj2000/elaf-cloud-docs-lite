"""Names of records the viewer may not read are masked in the sync lists (spec §4).

Jobs, synced files, record folders and log lines are transport records read by Cloud Documents
managers. They carry the name of the record, the attachment name and the folder path, stored by
the engine. A manager who may not read a record (record rules, another team) sees "(restricted)"
instead of those values, in every read (lists, forms, RPC) and in many-to-one labels.
"""
from collections import defaultdict

from odoo import models
from .cloud_compat import _, has_access


class ElafCloudMaskMixin(models.AbstractModel):
    _name = 'elaf.cloud.mask.mixin'
    _description = 'Cloud Documents: mask names of unreadable records'

    # Fields replaced by "(restricted)" when the viewer may not read the record of the row.
    _elaf_masked_fields = ()

    def _elaf_record_ref(self):
        """(model, id) of the business record of this row."""
        self.ensure_one()
        return self.res_model, self.res_id

    def _elaf_hidden_ids(self):
        """Ids of the rows of ``self`` whose record the current user may not read."""
        if self.env.su or not self:
            return set()
        refs = defaultdict(lambda: defaultdict(list))      # {model: {record id: [row ids]}}
        for row in self.sudo():
            model, rid = row._elaf_record_ref()
            if model and rid:
                refs[model][rid].append(row.id)
        hidden = set()
        for model, by_record in refs.items():
            rows = [rid for ids in by_record.values() for rid in ids]
            if model not in self.env:
                hidden.update(rows)
                continue
            Model = self.env[model].with_context(active_test=False)
            if not has_access(Model, 'read'):
                hidden.update(rows)
                continue
            existing = set(Model.sudo().browse(list(by_record)).exists().ids)
            readable = set(Model.search([('id', 'in', list(existing))]).ids) if existing else set()
            for record_id, row_ids in by_record.items():
                if record_id in existing and record_id not in readable:
                    hidden.update(row_ids)
        return hidden

    # Odoo 15 has no ``exportable`` field attribute (16+): it is accepted here and handed to the
    # export dialog through ``fields_get`` (Odoo 15's export dialog skips ``exportable: False``).
    def _valid_field_parameter(self, field, name):
        return name == 'exportable' or super()._valid_field_parameter(field, name)

    def fields_get(self, allfields=None, attributes=None):
        result = super().fields_get(allfields=allfields, attributes=attributes)
        if attributes and 'exportable' not in attributes:
            return result
        for fname, desc in result.items():
            field = self._fields.get(fname)
            if field is not None and getattr(field, 'exportable', True) is False:
                desc['exportable'] = False
        return result

    def _elaf_restricted_label(self):
        return _("(restricted)")

    def _read(self, fields):
        # Odoo 15 flushes only the fields being read before applying the record rules in ``_read``
        # (16+ also flushes the fields of the rules): the stored related ``company_id`` of a row
        # created in the same transaction must reach the database before the multi-company rule.
        if 'company_id' in self._fields:
            self.flush(['company_id'], self)
        return super()._read(fields)

    def _read_format(self, fnames, load='_classic_read'):
        result = super()._read_format(fnames, load)
        masked = [f for f in self._elaf_masked_fields if f in fnames]
        if 'display_name' in fnames:
            masked.append('display_name')
        if not masked or self.env.su:
            return result
        hidden = self._elaf_hidden_ids()
        if hidden:
            label = self._elaf_restricted_label()
            for vals in result:
                if vals.get('id') in hidden:
                    for fname in masked:
                        if vals.get(fname):
                            vals[fname] = label
        return result

    def name_get(self):
        # Odoo 15/16: many-to-one labels and display_name come from name_get (no _compute_display_name).
        result = super().name_get()
        hidden = self._elaf_hidden_ids()
        if not hidden:
            return result
        label = self._elaf_restricted_label()
        return [(rid, label if rid in hidden else name) for rid, name in result]
