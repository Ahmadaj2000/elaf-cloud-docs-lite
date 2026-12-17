"""Folder rules: which attachments go where (spec §3)."""
import re

from odoo import api, fields, models, tools
from odoo.exceptions import UserError

from . import cloud_domain
from .cloud_names import MAX_SEGMENTS, sanitize, sanitize_keeping, sanitize_path
from .cloud_compat import _, env_gettext, has_access

DEFAULT_TEMPLATE = '{model_label}/{record_name} ({id})'
BUILTIN_TOKENS = ('model_label', 'record_name', 'id', 'year', 'month', 'company', 'partner')
TOKEN_RE = re.compile(r'\{([^{}]*)\}')
MAX_TEMPLATE = 200
ID_TOKEN = '{id}'


class ElafCloudRule(models.Model):
    _name = 'elaf.cloud.rule'
    _description = 'Cloud folder rule'
    _order = 'sequence, id'
    _check_company_auto = True

    name = fields.Char(required=True)
    sequence = fields.Integer(default=10, help="The first matching rule (lowest sequence) wins.")
    active = fields.Boolean(default=True)
    account_id = fields.Many2one('elaf.cloud.account', required=True, ondelete='restrict', check_company=True,
                                 index=True)
    company_id = fields.Many2one('res.company', related='account_id.company_id', store=True, index=True)
    provider = fields.Selection(related='account_id.provider')
    model_id = fields.Many2one('ir.model', string='Model', required=True, ondelete='cascade',
                               domain=[('transient', '=', False)])
    model_name = fields.Char(related='model_id.model', store=True, index=True, string='Model name')
    domain = fields.Char(default='[]', help="Optional filter: a list of conditions with literal values, "
                                            "for example [(\"state\", \"=\", \"sale\")].")
    folder_template = fields.Char(
        required=True, default=DEFAULT_TEMPLATE,
        help="Folder of each record. Tokens: {model_label}, {record_name}, {id}, {year}, {month}, {company}, "
             "{partner} and any text or many-to-one field of the model, e.g. {name}. Use / for sub-folders.")
    direction = fields.Selection([('push', 'Odoo → Cloud'), ('two_way', 'Two-way')], default='push', required=True)
    storage_mode = fields.Selection(
        [('copy', 'Keep a copy in Odoo'), ('cloud_only', 'Cloud only')], default='copy', required=True,
        help="Cloud only: once the cloud copy is verified, the Odoo copy is replaced by a link. Features that "
             "read the file content inside Odoo (reprinting a stored report, attaching the file to an email, "
             "zip downloads) then get an empty file: use it for archives, not for documents Odoo still sends.")
    on_archive = fields.Selection([('keep', 'Keep the folder'), ('move', 'Move to "Archived"')],
                                  string='Archived records', default='keep', required=True)
    on_delete = fields.Selection([('keep', 'Keep the folder'), ('move', 'Move to "Deleted"'),
                                  ('delete', 'Delete the folder')], string='Deleted records', default='keep',
                                 required=True)
    delete_cloud_copy = fields.Boolean(
        string='Trash cloud copies of deleted attachments',
        help="When an attachment is deleted in Odoo, move its cloud copy to the provider's trash (recoverable "
             "there). Off: the cloud copy is kept.")
    last_run = fields.Datetime(readonly=True, copy=False)
    file_count = fields.Integer(compute='_compute_counts')
    pending_count = fields.Integer(compute='_compute_counts')
    failed_count = fields.Integer(compute='_compute_counts')
    edition_is_pro = fields.Boolean(compute='_compute_edition_is_pro')
    template_preview = fields.Char(compute='_compute_template_preview', string='Example folder')

    def _compute_counts(self):
        File = self.env['elaf.cloud.file'].sudo()
        Job = self.env['elaf.cloud.job'].sudo()
        for rule in self:
            rule.file_count = File.search_count([('rule_id', '=', rule.id), ('state', 'in', ('synced', 'cloud_only'))])
            rule.pending_count = Job.search_count([('rule_id', '=', rule.id), ('state', '=', 'pending')])
            rule.failed_count = Job.search_count([('rule_id', '=', rule.id), ('state', '=', 'failed')])

    def _compute_edition_is_pro(self):
        is_pro = self.env['elaf.cloud.edition']._elaf_cloud_is_pro()
        for rule in self:
            rule.edition_is_pro = is_pro

    @api.depends('folder_template', 'model_id', 'account_id.root_path')
    def _compute_template_preview(self):
        """Example folder of the newest record, computed with the current user's rights: the model
        and the template are checked first (deny-list, readable fields), and the record is read as
        the user, so the preview never shows a value the user may not read."""
        for rule in self:
            preview = False
            if rule.model_name and rule.model_name in self.env and rule.folder_template:
                try:
                    cloud_domain.check_model(self.env, rule.model_name)
                    rule._elaf_check_template(rule.folder_template, rule.model_name)
                    record = self.env[rule.model_name].search([], limit=1, order='id desc')
                    if record:
                        preview = '/'.join(rule._elaf_folder_parts(record, as_user=True))
                except Exception:  # noqa: BLE001 - a preview never blocks the form
                    preview = False
            rule.template_preview = preview

    # ------------------------------------------------------------------ validation
    def _elaf_validate(self, vals_list=None):
        """Validate the stored definition of each rule as the current user (every entry point)."""
        for rule in self:
            env = self.env
            cloud_domain.check_model(env, rule.model_name)
            parsed = cloud_domain.parse_domain(env, rule.model_name, rule.domain)
            rule._elaf_check_template(rule.folder_template, rule.model_name)
            if rule.direction == 'two_way' and ID_TOKEN not in (rule.folder_template or ''):
                raise UserError(_("A two-way rule needs {id} in its folder template (one folder per record)."))
            if parsed is not None:
                rule._elaf_check_scope(parsed)
            if rule.on_delete == 'delete' and not rule._elaf_cloud_delete_allowed():
                raise UserError(_("Deleting folders in the cloud must first be allowed in the settings "
                                      "(Cloud Documents > Configuration > Settings)."))
            if rule.account_id.company_id and parsed is not None:
                self.env['elaf.cloud.edition']._elaf_check_company(rule.account_id.company_id)

    def _elaf_cloud_delete_allowed(self):
        return False

    def _elaf_check_scope(self, domain):
        """The author of a rule must be able to read every record it covers (in the rule's company):
        the engine transports those records' files as superuser and shows their names in the queue
        and the log, so a rule may not reach records hidden from its author (spec §4)."""
        self.ensure_one()
        if self.env.su:
            return
        Model = self.env[self.model_name].with_context(active_test=False)
        scope = []
        field = Model._fields.get('company_id')
        if field is not None and field.type == 'many2one' and self.company_id:
            scope = ['|', ('company_id', '=', False), ('company_id', '=', self.company_id.id)]
        scope = scope + list(domain or [])
        visible_model = Model.with_company(self.company_id) if self.company_id else Model
        total = Model.sudo().search_count(scope)
        if total and visible_model.search_count(scope) < total:
            raise UserError(_(
                "This rule would also cover records you may not read. Narrow its filter, or ask a user who "
                "may read all of them to save it."))

    def _elaf_has_id_folder(self):
        """True when the template gives every record its own folder (``{id}`` in it)."""
        return ID_TOKEN in (self.sudo().folder_template or '')

    @api.model
    def _elaf_check_template(self, template, model_name):
        _ = env_gettext(self.env)
        template = (template or '').strip()
        if not template:
            raise UserError(_("The folder template is empty."))
        if len(template) > MAX_TEMPLATE:
            raise UserError(_("The folder template is too long."))
        if '..' in template.split('/'):
            raise UserError(_("The folder template may not contain “..”."))
        readable = cloud_domain.readable_fields(self.env, model_name)
        for token in TOKEN_RE.findall(template):
            if token in BUILTIN_TOKENS:
                continue
            desc = readable.get(token)
            if not desc or desc.get('type') not in ('char', 'many2one'):
                raise UserError(_("“{%s}” is not a valid token: use one of {model_label}, {record_name}, {id}, {year}, "
                                  "{month}, {company}, {partner} or a text/many-to-one field you may read.", token))
            if desc.get('type') == 'many2one' and not has_access(self.env[desc['relation']], 'read'):
                raise UserError(_("“{%s}” refers to records you may not read.", token))
        stripped = TOKEN_RE.sub('', template)
        if '{' in stripped or '}' in stripped:
            raise UserError(_("The folder template has an unmatched brace."))
        if len([p for p in re.split(r'/+', template) if p.strip()]) > MAX_SEGMENTS:
            raise UserError(_("The folder template has more than %s folder levels.", MAX_SEGMENTS))
        if ID_TOKEN in template:
            before, after = template.rsplit(ID_TOKEN, 1)
            if (before and (before[-1].isalnum() or before[-1] in '{}_')) or \
                    (after and (after[0].isalnum() or after[0] in '{}_')):
                raise UserError(_("Separate {id} from the text and the tokens around it, e.g. “{record_name} ({id})”."))

    @api.model_create_multi
    def create(self, vals_list):
        Edition = self.env['elaf.cloud.edition']
        Edition._elaf_lock_limits()
        before = Edition._elaf_snapshot()
        for vals in vals_list:
            Edition._elaf_check_rule_options(vals)
        rules = super().create(vals_list)
        for rule in rules:
            # Defaults (also ``default_*`` context keys) are checked too, on the stored values.
            Edition._elaf_check_rule_options({'direction': rule.direction, 'storage_mode': rule.storage_mode,
                                              'on_archive': rule.on_archive, 'on_delete': rule.on_delete})
        rules._elaf_validate()
        Edition._elaf_check_limits(before)
        self.env.registry.clear_caches()
        return rules

    def write(self, vals):
        Edition = self.env['elaf.cloud.edition']
        if not self.env.su and 'last_run' in vals:
            raise UserError(_("The last run is set by Cloud Documents only."))
        Edition._elaf_check_rule_options(vals)
        if vals.get('active'):
            Edition._elaf_lock_limits()
        before = Edition._elaf_snapshot()
        res = super().write(vals)
        if set(vals) & {'model_id', 'domain', 'folder_template', 'direction', 'on_delete', 'account_id', 'active'}:
            self._elaf_validate()
        if vals.get('active'):
            Edition._elaf_check_limits(before)
        self.env.registry.clear_caches()
        return res

    def unlink(self):
        res = super().unlink()
        self.env.registry.clear_caches()
        return res

    # ------------------------------------------------------------------ matching (engine)
    @api.model
    @tools.ormcache()
    def _elaf_rule_models(self):
        """{model: account id of its first active rule}: the cheap check of the attachment
        producers (the consumer evaluates the rule domains)."""
        self.env['elaf.cloud.rule'].flush_model(['active', 'model_name', 'account_id', 'sequence'])
        self.env['elaf.cloud.account'].flush_model(['active'])
        self.env.cr.execute("""
            SELECT DISTINCT ON (r.model_name) r.model_name, r.account_id
              FROM elaf_cloud_rule r JOIN elaf_cloud_account a ON a.id = r.account_id
             WHERE r.active AND a.active AND r.model_name IS NOT NULL
             ORDER BY r.model_name, r.sequence, r.id""")
        return dict(self.env.cr.fetchall())

    def _elaf_domain(self):
        """The stored domain as a list. It was validated when the rule was saved; it is parsed again
        (literals only) so a tampered value can never run code."""
        self.ensure_one()
        import ast
        try:
            value = ast.literal_eval((self.domain or '[]').strip() or '[]')
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            return None
        return value if isinstance(value, list) else None

    @api.model
    def _elaf_rule_for(self, res_model, res_id):
        """The first active rule matching a record (sequence order), evaluated as superuser on the
        record's company: the rule domain was validated with its author's rights when saved; the
        result is only used to transport files, never shown to a user."""
        if res_model not in self._elaf_rule_models():
            return self.browse()
        record = self.env[res_model].sudo().with_context(active_test=False).browse(res_id).exists()
        if not record:
            return self.browse()
        company = record['company_id'] if 'company_id' in record._fields and \
            record._fields['company_id'].type == 'many2one' else self.env['res.company']
        rules = self.sudo().search([('model_name', '=', res_model), ('active', '=', True),
                                    ('account_id.active', '=', True)])
        for rule in rules:
            if company and rule.company_id and rule.company_id != company:
                continue
            domain = rule._elaf_domain()
            if domain is None:
                continue
            if not domain:
                return rule
            Model = self.env[res_model].sudo().with_context(active_test=False)
            if rule.company_id:
                Model = Model.with_company(rule.company_id)
            try:
                # Savepoint: on Odoo 16/17 a failing query aborts the transaction (the queue goes on).
                with self.env.cr.savepoint():
                    matched = Model.search_count([('id', '=', res_id)] + domain)
                if matched:
                    return rule
            except Exception:  # noqa: BLE001 - a domain broken by a later module update never blocks the queue
                continue
        return self.browse()

    # ------------------------------------------------------------------ folders
    def _elaf_folder_parts(self, record, as_user=False):
        """The sanitised folder path of ``record``: [account base folder] + template segments.

        The segment holding ``{id}`` keeps the id (and the text around it) whatever the length of
        the other values, so a long record name can never produce another record's folder name.
        ``as_user``: render with the current user's rights (previews); the engine renders as
        superuser for transport only."""
        self.ensure_one()
        # sudo: reads the rule's own configuration (model label, account folder); the template was
        # validated against the fields its author may read.
        rule = self if as_user else self.sudo()
        provider = rule.account_id.provider or 'gdrive'
        values = rule._elaf_token_values(record, as_user=as_user)

        def render(text):
            return TOKEN_RE.sub(lambda m: str(values.get(m.group(1), '') or '').replace('/', '-'), text)
        parts = []
        for segment in re.split(r'/+', rule.folder_template or DEFAULT_TEMPLATE):
            if not segment.strip():
                continue
            if ID_TOKEN in segment:
                head, tail = segment.rsplit(ID_TOKEN, 1)
                literal = re.search(r'[^{}]*$', head).group(0)
                head = head[:len(head) - len(literal)]
                parts.append(sanitize_keeping(render(head), literal + values['id'], render(tail), provider))
                continue
            rendered = render(segment)
            if rendered.strip():
                parts.append(sanitize(rendered, provider))
        base = sanitize_path(rule.account_id.root_path or '', provider)
        return base + parts

    def _elaf_token_values(self, record, as_user=False):
        self.ensure_one()
        if not as_user:
            record = record.sudo()
        date = record.create_date or fields.Datetime.now()
        values = {
            'model_label': self.model_id.sudo().name or record._description,
            'record_name': record.display_name or '',
            'id': str(record.id),
            'year': '%04d' % date.year,
            'month': '%02d' % date.month,
            'company': (record.company_id.name if 'company_id' in record._fields
                        and record._fields['company_id'].type == 'many2one' and record.company_id
                        else self.company_id.name or ''),
            'partner': (record.partner_id.display_name if 'partner_id' in record._fields
                        and record._fields['partner_id'].type == 'many2one' else ''),
        }
        for token in TOKEN_RE.findall(self.folder_template or ''):
            if token in values or token not in record._fields:
                continue
            field = record._fields[token]
            if field.type == 'char':
                values[token] = record[token] or ''
            elif field.type == 'many2one':
                values[token] = record[token].display_name or ''
        return values

    @api.model
    def _elaf_sanitize(self, name, provider):
        return sanitize(name, provider)

    # ------------------------------------------------------------------ actions
    def action_open_files(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('elaf_cloud_docs_lite.action_cloud_file')
        action['domain'] = [('rule_id', '=', self.id)]
        return action

    def action_open_jobs(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('elaf_cloud_docs_lite.action_cloud_job')
        action['domain'] = [('rule_id', '=', self.id)]
        return action
