"""Edition hook, Lite limits and usage counter of Cloud Documents (docs/FREEMIUM_SPEC.md §A).

Lite: Google Drive only, 1 account, 1 rule (so one model), Odoo -> Cloud only, keep-a-copy only,
one company, and up to 200 files synced in total (a cumulative counter that never decreases).
The limits are Python constants by design. They are not DRM: anyone with SQL access can change
local rows.
"""
from odoo import api, fields, models
from odoo.exceptions import UserError
from .cloud_compat import _, env_gettext

# Store compliance switch (FREEMIUM_SPEC §C). When False the cumulative file cap is off; the
# functional limits (provider, accounts, rules, direction, storage mode, one company) stay.
ELAF_USAGE_CAPS_ENABLED = True

LITE_MAX_ACCOUNTS = 1
LITE_MAX_RULES = 1
LITE_MAX_FILES = 200
LITE_PROVIDERS = ('gdrive',)
LITE_DIRECTIONS = ('push',)
LITE_STORAGE_MODES = ('copy',)
PRO_URL = 'https://apps.odoo.com/apps/modules/14.0/elaf_cloud_docs'
SUPPORT_EMAIL = 'info@elaf-development.com'
USAGE_FILES = 'files'
FIRST_PROMPT_KEY = 'elaf_cloud_docs_lite.first_prompt_done'

PROVIDERS = [
    ('gdrive', 'Google Drive'),
    ('onedrive', 'OneDrive / SharePoint'),
    ('dropbox', 'Dropbox'),
    ('s3', 'Amazon S3 / S3-compatible'),
]


class ElafCloudEdition(models.AbstractModel):
    _name = 'elaf.cloud.edition'
    _description = 'Cloud Documents edition helpers'

    @api.model
    def _elaf_cloud_is_pro(self):
        """Pro overrides this hook and returns True; every Lite limit checks it."""
        return False

    @api.model
    def _elaf_lite_limited(self):
        return not self._elaf_cloud_is_pro()

    @api.model
    def _elaf_caps_active(self):
        return ELAF_USAGE_CAPS_ENABLED and self._elaf_lite_limited()

    @api.model
    def _elaf_pro_only(self, feature):
        raise UserError(_(
            "%(feature)s is available in the Pro edition of Cloud Documents. "
            "Open Cloud Documents > Lite vs Pro to compare editions.", feature=feature))

    # ------------------------------------------------------------------ functional limits
    @api.model
    def _elaf_allowed_providers(self):
        return LITE_PROVIDERS

    @api.model
    def _elaf_allowed_directions(self):
        return LITE_DIRECTIONS

    @api.model
    def _elaf_allowed_storage_modes(self):
        return LITE_STORAGE_MODES

    @api.model
    def _elaf_check_provider(self, provider):
        if provider and provider not in self._elaf_allowed_providers():
            label = dict(PROVIDERS).get(provider, provider)
            self._elaf_pro_only(_("The provider “%s”", label))

    @api.model
    def _elaf_check_rule_options(self, vals):
        """Pro-only rule options refused in Lite (create and write, any entry point)."""
        if not self._elaf_lite_limited():
            return
        _ = env_gettext(self.env)
        if vals.get('direction') and vals['direction'] not in self._elaf_allowed_directions():
            self._elaf_pro_only(_("Two-way sync"))
        if vals.get('storage_mode') and vals['storage_mode'] not in self._elaf_allowed_storage_modes():
            self._elaf_pro_only(_("Cloud-only storage"))
        if vals.get('on_archive') and vals['on_archive'] != 'keep':
            self._elaf_pro_only(_("Moving the folder of archived records"))
        if vals.get('on_delete') and vals['on_delete'] != 'keep':
            self._elaf_pro_only(_("Moving or deleting the folder of deleted records"))

    # ------------------------------------------------------------------ company
    @api.model
    def _elaf_bound_company(self, exclude_ids=()):
        """Lite works with one company: the company of the first account (``exclude_ids``: accounts
        being changed), or an empty recordset when there is none yet.
        sudo: reads which company the accounts belong to, no business data."""
        domain = [('id', 'not in', list(exclude_ids))] if exclude_ids else []
        account = self.env['elaf.cloud.account'].sudo().with_context(active_test=False).search(
            domain, order='id', limit=1)
        return account.company_id

    @api.model
    def _elaf_check_company(self, company, exclude_ids=()):
        if not self._elaf_lite_limited() or not company:
            return
        bound = self._elaf_bound_company(exclude_ids)
        if bound and company != bound:
            raise UserError(_(
                "The Lite edition works with one company: %(company)s. "
                "The Pro edition supports multi-company.", company=bound.name))

    # ------------------------------------------------------------------ structural limits
    @api.model
    def _elaf_lock_limits(self):
        """Serialise operations that may increase Lite usage (FREEMIUM_SPEC §A.1): lock the usage
        row, so a concurrent creation waits and then sees the other transaction's rows."""
        if not self._elaf_lite_limited():
            return
        self.env['elaf.cloud.usage']._elaf_row(USAGE_FILES, lock=True)

    @api.model
    def _elaf_counts(self):
        """Database-wide counts, archived included (sudo: counting rows for the limits)."""
        Account = self.env['elaf.cloud.account'].sudo().with_context(active_test=False)
        Rule = self.env['elaf.cloud.rule'].sudo().with_context(active_test=False)
        return Account.search_count([]), Rule.search_count([])

    @api.model
    def _elaf_check_limits(self, before=None):
        """Refuse an operation that increases the number of accounts or rules beyond Lite.

        Never hostage: a count already above the limit (after uninstalling Pro) may stay or go
        down; only increases are refused."""
        if not self._elaf_lite_limited():
            return
        n_accounts, n_rules = self._elaf_counts()
        b_accounts, b_rules = before if before else (None, None)
        if n_accounts > LITE_MAX_ACCOUNTS and (b_accounts is None or n_accounts > b_accounts):
            raise UserError(_(
                "The Lite edition allows %(limit)s cloud account (archived accounts count too). "
                "The Pro edition has unlimited accounts on Google Drive, OneDrive/SharePoint, Dropbox and S3.",
                limit=LITE_MAX_ACCOUNTS))
        if n_rules > LITE_MAX_RULES and (b_rules is None or n_rules > b_rules):
            raise UserError(_(
                "The Lite edition allows %(limit)s folder rule (archived rules count too), so one model. "
                "The Pro edition has unlimited rules.", limit=LITE_MAX_RULES))

    @api.model
    def _elaf_snapshot(self):
        if not self._elaf_lite_limited():
            return None
        return self._elaf_counts()

    # ------------------------------------------------------------------ usage card
    @api.model
    def _elaf_usage(self):
        is_pro = self._elaf_cloud_is_pro()
        caps = self._elaf_caps_active()
        n_accounts, n_rules = self._elaf_counts()
        row = self.env['elaf.cloud.usage']._elaf_row(USAGE_FILES)
        used = row.used
        # sudo: counts of queued uploads waiting for Pro (no file names).
        needs_pro = self.env['elaf.cloud.job'].sudo().search_count([('state', '=', 'needs_pro')])
        pct = min(100, round(used * 100.0 / LITE_MAX_FILES)) if LITE_MAX_FILES else 0
        return {
            'is_pro': is_pro,
            'caps_enabled': caps,
            'files_used': used,
            'files_limit': LITE_MAX_FILES,
            'files_left': max(0, LITE_MAX_FILES - used),
            'pct': pct,
            'tone': 'bad' if pct >= 100 else ('warn' if pct >= 80 else ''),
            'files_full': caps and used >= LITE_MAX_FILES,
            'needs_pro': needs_pro,
            'accounts_used': n_accounts,
            'accounts_limit': LITE_MAX_ACCOUNTS,
            'rules_used': n_rules,
            'rules_limit': LITE_MAX_RULES,
            'company': (self._elaf_bound_company() or self.env.company).name if not is_pro else '',
        }

    @api.model
    def _elaf_milestone(self, usage):
        """Non-intrusive prompt on the dashboard only (FREEMIUM_SPEC §A.5)."""
        if usage['is_pro'] or not usage['caps_enabled']:
            return False
        if usage['files_full']:
            return 'exhausted'
        if usage['pct'] >= 80:
            return 'warn'
        ICP = self.env['ir.config_parameter'].sudo()
        if usage['files_used'] and not ICP.get_param(FIRST_PROMPT_KEY):
            # sudo: a one-time UI flag, not configuration.
            ICP.set_param(FIRST_PROMPT_KEY, '1')
            return 'first'
        return False


class ElafCloudUsage(models.Model):
    """Cumulative usage counters (one row per key). Nobody may write them: only the engine
    changes them, through SQL in the transaction of the operation it counts."""
    _name = 'elaf.cloud.usage'
    _description = 'Cloud Documents usage counter'
    _rec_name = 'key'

    key = fields.Char(required=True, readonly=True)
    used = fields.Integer(readonly=True)
    cap = fields.Integer(string="Limit", readonly=True)
    last_used_at = fields.Datetime(readonly=True)

    _sql_constraints = [('key_uniq', 'unique(key)', 'One counter per key.')]

    @api.model_create_multi
    def create(self, vals_list):
        if not (self.env.su and self.env.context.get('elaf_cloud_usage_internal')):
            raise UserError(_("Usage counters are maintained by Cloud Documents only."))
        return super().create(vals_list)

    def write(self, vals):
        if not (self.env.su and self.env.context.get('elaf_cloud_usage_internal')):
            raise UserError(_("Usage counters are maintained by Cloud Documents only."))
        return super().write(vals)

    def unlink(self):
        if not (self.env.su and self.env.context.get('elaf_cloud_usage_internal')):
            raise UserError(_("Usage counters are maintained by Cloud Documents only."))
        return super().unlink()

    @api.model
    def _elaf_row(self, key, lock=False):
        """The counter row of ``key`` (created when missing). sudo: internal counter."""
        cr = self.env.cr
        cr.execute("INSERT INTO elaf_cloud_usage (key, used, cap, create_date, write_date) "
                   "VALUES (%s, 0, %s, now() at time zone 'UTC', now() at time zone 'UTC') "
                   "ON CONFLICT (key) DO NOTHING", (key, LITE_MAX_FILES))
        if lock:
            cr.execute("SELECT id FROM elaf_cloud_usage WHERE key = %s FOR UPDATE", (key,))
        else:
            cr.execute("SELECT id FROM elaf_cloud_usage WHERE key = %s", (key,))
        row = self.sudo().browse(cr.fetchone()[0])
        row.flush()     # Odoo 15: invalidate_cache does not flush
        row.invalidate_cache(ids=row.ids)
        return row

    @api.model
    def _elaf_consume(self, key=USAGE_FILES):
        """Count one unit atomically, in the transaction of the operation. Returns False when the
        Lite cap is reached (nothing counted); a rolled-back operation never consumes."""
        self._elaf_row(key)
        capped = self.env['elaf.cloud.edition']._elaf_caps_active()
        cr = self.env.cr
        if capped:
            cr.execute("UPDATE elaf_cloud_usage SET used = used + 1, last_used_at = now() at time zone 'UTC' "
                       "WHERE key = %s AND used < %s RETURNING used", (key, LITE_MAX_FILES))
        else:
            cr.execute("UPDATE elaf_cloud_usage SET used = used + 1, last_used_at = now() at time zone 'UTC' "
                       "WHERE key = %s RETURNING used", (key,))
        row = cr.fetchone()
        usage = self.sudo().search([('key', '=', key)])
        usage.invalidate_cache(ids=usage.ids)
        return bool(row)
