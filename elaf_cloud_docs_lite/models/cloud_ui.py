"""RPC endpoints of the dashboard, the comparison page and the record panel.

Every method re-checks the caller's group (they are reachable by ``orm.call``). The record panel
is computed for the viewing user: the record is read with their rights and only the attachments
they may read are listed (no sudo decides what a user sees).
"""
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .cloud_account import MANAGER_GROUP, USER_GROUP, check_manager
from .cloud_edition import (LITE_MAX_ACCOUNTS, LITE_MAX_FILES, LITE_MAX_RULES, PRO_URL, PROVIDERS,
                            SUPPORT_EMAIL)
from .cloud_compat import _, env_gettext, check_access, trigger_cron

RECENT_FAILURES = 10


def check_user(env):
    if not env.user.has_group(USER_GROUP):
        raise AccessError(_("You need the Cloud Documents / User access right."))


def https_or_false(url):
    return url if url and str(url).startswith('https://') else False


class ElafCloudDashboard(models.AbstractModel):
    _name = 'elaf.cloud.dashboard'
    _description = 'Cloud Documents dashboard'

    # ------------------------------------------------------------------ dashboard
    @api.model
    def get_dashboard_data(self):
        check_manager(self.env)
        _ = env_gettext(self.env)
        Edition = self.env['elaf.cloud.edition']
        # Read as the manager: record rules (company) apply to accounts, rules, files and jobs.
        Account = self.env['elaf.cloud.account']
        File = self.env['elaf.cloud.file']
        Job = self.env['elaf.cloud.job']
        Rule = self.env['elaf.cloud.rule']
        since = fields.Datetime.now() - timedelta(days=30)
        accounts = Account.search([])
        providers = dict(PROVIDERS)
        states = dict(Account._fields['state']._description_selection(self.env))
        account_rows = []
        for account in accounts:
            account_rows.append({
                'id': account.id, 'name': account.name, 'provider': providers.get(account.provider, account.provider),
                'state': account.state, 'state_label': states.get(account.state, account.state),
                'connected_as': account.connected_as or '', 'last_error': account.last_error or '',
                'last_sync': fields.Datetime.to_string(account.last_sync) if account.last_sync else '',
                'quota_used': int(account.quota_used or 0), 'quota_total': int(account.quota_total or 0),
                'pending': account.job_pending_count, 'failed': account.job_failed_count,
            })
        synced_domain = [('state', 'in', ('synced', 'cloud_only'))]
        recent_domain = synced_domain + [('last_sync', '>=', fields.Datetime.to_string(since))]
        # Odoo 15/16: read_group returns dicts (no 17-style _read_group).
        [totals] = File.read_group([('state', '=', 'cloud_only')], ['size:sum'], [], lazy=False)
        cloud_only_count, space_saved = totals['__count'], totals['size'] or 0
        failures = Job.search([('state', '=', 'failed')], order='id desc', limit=RECENT_FAILURES)
        # Names of records the manager may not read are masked, as in the lists.
        hidden = failures._elaf_hidden_ids()
        restricted = failures._elaf_restricted_label()
        actions = {}
        failure_rows = [{
            'id': job.id,
            'name': restricted if job.id in hidden else (
                job.attachment_name or (job.folder_id.path if job.folder_id else '') or ''),
            'record': restricted if job.id in hidden else (job.record_name or ''),
            'error': restricted if job.id in hidden else (job.error or ''), 'account': job.account_id.name,
            'action': dict(Job._fields['action']._description_selection(self.env)).get(job.action, job.action),
            'date': fields.Datetime.to_string(job.write_date) if job.write_date else '',
        } for job in failures]
        rule_rows = [{
            'id': rule.id, 'name': rule.name, 'model': rule.model_id.sudo().name or rule.model_name or '',
            'account': rule.account_id.name, 'files': rule.file_count, 'pending': rule.pending_count,
            'failed': rule.failed_count, 'active': rule.active,
            'direction': dict(Rule._fields['direction']._description_selection(self.env)).get(rule.direction),
            'storage': dict(Rule._fields['storage_mode']._description_selection(self.env)).get(rule.storage_mode),
        } for rule in Rule.with_context(active_test=False).search([])]
        usage = Edition._elaf_usage()
        kpis = {
            'accounts': len(accounts),
            'accounts_connected': len(accounts.filtered(lambda a: a.state == 'connected')),
            'accounts_error': len(accounts.filtered(lambda a: a.state == 'error')),
            'accounts_demo': len(accounts.filtered(lambda a: a.state == 'demo')),
            'files_total': File.search_count(synced_domain),
            'files_30d': File.search_count(recent_domain),
            'pending': Job.search_count([('state', '=', 'pending')]),
            'failed': Job.search_count([('state', '=', 'failed')]),
            'needs_pro': Job.search_count([('state', '=', 'needs_pro')]),
            'space_saved': int(space_saved or 0),
            'cloud_only': cloud_only_count,
            'conflicts': File.search_count([('has_conflict', '=', True)]),
        }
        actions['accounts'] = self._elaf_action('elaf.cloud.account', _("Cloud accounts"), [])
        actions['accounts_error'] = self._elaf_action('elaf.cloud.account', _("Accounts in error"),
                                                      [('state', '=', 'error')])
        actions['files_30d'] = self._elaf_action('elaf.cloud.file', _("Files synced in the last 30 days"),
                                                 recent_domain)
        actions['files_total'] = self._elaf_action('elaf.cloud.file', _("Synced files"), synced_domain)
        actions['pending'] = self._elaf_action('elaf.cloud.job', _("Pending jobs"), [('state', '=', 'pending')])
        actions['failed'] = self._elaf_action('elaf.cloud.job', _("Failed jobs"), [('state', '=', 'failed')])
        actions['needs_pro'] = self._elaf_action('elaf.cloud.job', _("Waiting for Pro"),
                                                 [('state', '=', 'needs_pro')])
        actions['cloud_only'] = self._elaf_action('elaf.cloud.file', _("Cloud-only files"),
                                                  [('state', '=', 'cloud_only')])
        actions['conflicts'] = self._elaf_action('elaf.cloud.file', _("Files with a conflict"),
                                                 [('has_conflict', '=', True)])
        actions['log'] = self._elaf_action('elaf.cloud.log', _("Log"), [])
        result = {
            'is_pro': usage['is_pro'],
            'usage': usage,
            'milestone': Edition._elaf_milestone(usage),
            'kpis': kpis,
            'accounts': account_rows,
            'failures': failure_rows,
            'rules': rule_rows,
            'actions': actions,
            'locked': [] if usage['is_pro'] else self._elaf_pro_feature_labels(),
            'can_configure': self.env.user.has_group('base.group_system'),
        }
        self._elaf_dashboard_extend(result)
        return result

    @api.model
    def _elaf_dashboard_extend(self, result):
        """Hook for Pro."""
        return result

    @api.model
    def _elaf_action(self, model, name, domain):
        # Odoo 15: an action handed to the web client by an RPC (not /web/action/load, which renames
        # the view types) must name the list view 'list'; 'tree' would open an empty form.
        return {'type': 'ir.actions.act_window', 'res_model': model, 'name': name, 'domain': domain,
                'views': [[False, 'list'], [False, 'form']], 'target': 'current'}

    @api.model
    def _elaf_pro_feature_labels(self):
        _ = env_gettext(self.env)
        return [
            _("OneDrive / SharePoint, Dropbox and Amazon S3 (and S3-compatible) accounts"),
            _("Unlimited accounts, rules and files"),
            _("Two-way sync: files added, renamed or deleted in the cloud"),
            _("Cloud-only storage: free database and filestore space"),
            _("Archived and deleted records: move or delete their folders"),
            _("Conflict list, Sync now per record and per rule"),
            _("Initial sync of existing attachments (with a dry run)"),
            _("Multi-company"),
        ]

    @api.model
    def retry_job(self, job_id):
        check_manager(self.env)
        job = self.env['elaf.cloud.job'].browse(int(job_id)).exists()
        if not job:
            raise UserError(_("This job no longer exists."))
        job.action_retry()
        return True

    @api.model
    def run_now(self):
        """Ask the queue cron to run as soon as possible (never processes jobs in this request)."""
        check_manager(self.env)
        trigger_cron(self.env.ref('elaf_cloud_docs_lite.cron_cloud_queue'))
        return True

    # ------------------------------------------------------------------ comparison page
    @api.model
    def get_edition_comparison(self):
        check_user(self.env)
        _ = env_gettext(self.env)
        usage = self.env['elaf.cloud.edition']._elaf_usage()
        yes, no = True, False
        features = [
            (_("Google Drive (My Drive and shared drives)"), yes, yes),
            (_("Folder per record from a template, files of the record uploaded automatically"), yes, yes),
            (_("Queue with retries, back-off and an append-only log"), yes, yes),
            (_("Record panel: the cloud folder and the synced files, with each user's own rights"), yes, yes),
            (_("Dashboard, English and Arabic"), yes, yes),
            (_("Cloud accounts"), str(LITE_MAX_ACCOUNTS), _("Unlimited")),
            (_("Folder rules (models)"), str(LITE_MAX_RULES), _("Unlimited")),
            (_("Files synced in total"), str(LITE_MAX_FILES), _("Unlimited")),
            (_("Companies"), _("One"), _("Multi-company")),
            (_("OneDrive / SharePoint"), no, yes),
            (_("Dropbox"), no, yes),
            (_("Amazon S3, Wasabi, MinIO, Backblaze B2, DigitalOcean Spaces"), no, yes),
            (_("Two-way sync (added, renamed and deleted in the cloud)"), no, yes),
            (_("Cloud-only storage after a verified upload"), no, yes),
            (_("Folders of archived and deleted records"), no, yes),
            (_("Conflict list"), no, yes),
            (_("Sync now per record and per rule"), no, yes),
            (_("Initial sync of existing attachments with a dry run"), no, yes),
        ]
        File = self.env['elaf.cloud.file']
        value = {'files': 0, 'records': 0, 'size': 0, 'needs_pro': usage['needs_pro']}
        if self.env.user.has_group(MANAGER_GROUP):
            synced = File.search([('state', 'in', ('synced', 'cloud_only'))])
            value.update(files=len(synced), records=len(set((f.res_model, f.res_id) for f in synced)),
                         size=int(sum(synced.mapped('size'))))
        return {
            'usage': usage,
            'pro_url': PRO_URL,
            'support_email': SUPPORT_EMAIL,
            'features': [{'label': f[0], 'lite': f[1], 'pro': f[2]} for f in features],
            'limits': [
                _("Google Drive only."),
                _("%s cloud account.", LITE_MAX_ACCOUNTS),
                _("%s folder rule, so one model of your choice.", LITE_MAX_RULES),
                _("Odoo to cloud only, keeping a copy in Odoo."),
                _("Up to %s files synced in total (a cumulative counter that never decreases). Further files "
                  "wait in the queue as “Needs Pro”.", LITE_MAX_FILES),
                _("One company."),
                _("Files already synced stay available, settings stay editable and the account can always be "
                  "removed."),
            ],
            'value': value,
        }

    # ------------------------------------------------------------------ record panel
    @api.model
    def has_cloud_rule(self, res_model):
        """Cheap check used by the form view menu: is there an active rule for this model?"""
        if not self.env.user.has_group(USER_GROUP):
            return False
        return isinstance(res_model, str) and res_model in self.env['elaf.cloud.rule']._elaf_rule_models()

    @api.model
    def get_record_panel(self, res_model, res_id):
        check_user(self.env)
        _ = env_gettext(self.env)
        if not isinstance(res_model, str) or res_model not in self.env or not isinstance(res_id, int):
            raise UserError(_("Unknown record."))
        record = self.env[res_model].browse(res_id).exists()
        if not record:
            raise UserError(_("Unknown record."))
        check_access(record, 'read')
        # As the user: only the attachments they may read.
        atts = self.env['ir.attachment'].search([('res_model', '=', res_model), ('res_id', '=', res_id)])
        # sudo: sync rows of those attachments only (internal records, no other data).
        files = self.env['elaf.cloud.file'].sudo().search([('attachment_id', 'in', atts.ids)])
        folder = self.env['elaf.cloud.folder'].sudo().search(
            [('res_model', '=', res_model), ('res_id', '=', res_id), ('state', 'in', ('active', 'archived'))],
            order='id desc', limit=1)
        states = dict(self.env['elaf.cloud.file']._fields['state']._description_selection(self.env))
        by_att = {f.attachment_id.id: f for f in files}
        rows = []
        for att in atts:
            file = by_att.get(att.id)
            rows.append({
                'attachment_id': att.id, 'name': att.name,
                'state': file.state if file else 'not_synced',
                'state_label': states.get(file.state, file.state) if file else _("Not synced"),
                'web_url': https_or_false(file.web_url) if file else False,
                'last_sync': fields.Datetime.to_string(file.last_sync) if file and file.last_sync else '',
                'size': int(file.size) if file else int(att.file_size or 0),
                'conflict': bool(file and file.has_conflict),
                'provider': dict(PROVIDERS).get(file.account_id.provider) if file else '',
            })
        return {
            'has_rule': res_model in self.env['elaf.cloud.rule']._elaf_rule_models(),
            'folder_url': https_or_false(folder.web_url),
            'folder_path': self._elaf_visible_path(folder, record),
            'provider': dict(PROVIDERS).get(folder.account_id.provider, '') if folder else '',
            'files': rows,
            'is_pro': self.env['elaf.cloud.edition']._elaf_cloud_is_pro(),
            'can_sync': self._elaf_can_sync_record(record),
        }

    @api.model
    def _elaf_visible_path(self, folder, record):
        """The folder path, only when the viewer could render it with their own rights: a template
        may use fields of related records the viewer may not read (spec §4)."""
        if not folder or not folder.path:
            return ''
        rule = folder.rule_id
        if rule:
            try:
                # sudo rule (its own configuration), the record with the viewer's rights.
                rule.sudo()._elaf_folder_parts(record.with_env(self.env), as_user=True)
            except AccessError:
                return ''
        return folder.path

    @api.model
    def _elaf_can_sync_record(self, record):
        """Pro: "Sync now" on a record."""
        return False
