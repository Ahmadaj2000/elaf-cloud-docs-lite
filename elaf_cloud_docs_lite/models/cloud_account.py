"""Cloud accounts (one per connected storage) and the provider registry (spec §2)."""
import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .adapters import GoogleDriveAdapter
from .adapters.base import new_pkce, new_state
from .cloud_edition import PROVIDERS
from .cloud_http import INTERACTIVE_TIMEOUT, JOB_TIMEOUT, CloudError, CloudHttp, redact
from .cloud_compat import _, env_gettext, check_access

_logger = logging.getLogger(__name__)

CALLBACK_PATH = '/elaf_cloud/oauth/callback'
MANAGER_GROUP = 'elaf_cloud_docs_lite.group_cloud_manager'
USER_GROUP = 'elaf_cloud_docs_lite.group_cloud_user'
TEST_THROTTLE_SECONDS = 10
KEY_CLIENT = 'client_secret'
KEY_REFRESH = 'refresh_token'
KEY_ACCESS = 'access_token'
KEY_S3 = 's3_secret_key'
# Written by the engine only (through sudo): refused from any other caller (RPC, import, form).
PROTECTED_FIELDS = {'state', 'last_error', 'connected_as', 'last_sync', 'last_test_at', 'quota_used',
                    'quota_total', 'quota_checked_at', 'changes_cursor'}


def check_manager(env):
    if not env.user.has_group(MANAGER_GROUP):
        raise AccessError(_("You need the Cloud Documents / Manager access right."))


def check_system(env):
    if not env.user.has_group('base.group_system'):
        raise AccessError(_("Only administrators (Settings) may manage cloud credentials."))


class ElafCloudProvider(models.AbstractModel):
    """Registry of provider adapters. Pro extends ``_elaf_adapter_classes``."""
    _name = 'elaf.cloud.provider'
    _description = 'Cloud Documents provider registry'

    @api.model
    def _elaf_adapter_classes(self):
        return {'gdrive': GoogleDriveAdapter}

    @api.model
    def _elaf_adapter_class(self, code):
        cls = self._elaf_adapter_classes().get(code)
        if not cls:
            self.env['elaf.cloud.edition']._elaf_check_provider(code)
            raise UserError(_("The provider “%s” is not available.", code))
        return cls


class AccountCredentials(object):
    """Gives adapters a valid access token (refreshed on expiry or on a 401) and the secrets."""

    def __init__(self, account):
        self.account = account

    def access_token(self, force=False):
        return self.account._elaf_access_token(force=force)

    def client_secret(self):
        return self.account._elaf_secret(KEY_CLIENT)

    def secret_key(self):
        return self.account._elaf_secret(KEY_S3)


class ElafCloudAccount(models.Model):
    _name = 'elaf.cloud.account'
    _description = 'Cloud account'
    _order = 'sequence, id'
    _check_company_auto = True

    name = fields.Char(required=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    provider = fields.Selection(PROVIDERS, required=True, default='gdrive')
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company, index=True)
    state = fields.Selection([
        ('draft', 'Not connected'),
        ('connected', 'Connected'),
        ('error', 'Error'),
        ('demo', 'Demo (no connection)'),
    ], default='draft', required=True, readonly=True, copy=False)
    last_error = fields.Text(readonly=True, copy=False)
    connected_as = fields.Char(readonly=True, copy=False)
    last_sync = fields.Datetime(readonly=True, copy=False)
    last_test_at = fields.Datetime(readonly=True, copy=False)
    client_id = fields.Char(string='Client ID', help="The OAuth client (application) ID of your own app registration.")
    root_folder_id = fields.Char(
        string='Root folder ID',
        help="Optional. Google Drive: the ID of the folder under which Odoo creates its folders (the last part of "
             "the folder's address). Empty: the root of My Drive (or of the shared drive).")
    drive_id = fields.Char(
        string='Shared drive ID',
        help="Optional. Google Drive: the ID of a shared drive. Pro (OneDrive/SharePoint): the drive ID of a "
             "SharePoint document library.")
    root_path = fields.Char(string='Base folder', default='Odoo',
                            help="Folder created under the root for everything this account stores.")
    quota_used = fields.Float(readonly=True, copy=False, digits=(16, 0))
    quota_total = fields.Float(readonly=True, copy=False, digits=(16, 0))
    quota_checked_at = fields.Datetime(readonly=True, copy=False)
    changes_cursor = fields.Char(readonly=True, copy=False, groups='base.group_system')
    rule_ids = fields.One2many('elaf.cloud.rule', 'account_id', string='Rules')
    job_pending_count = fields.Integer(compute='_compute_counts')
    job_failed_count = fields.Integer(compute='_compute_counts')
    file_count = fields.Integer(compute='_compute_counts')
    redirect_uri = fields.Char(compute='_compute_redirect_uri', string='Redirect URI')
    edition_is_pro = fields.Boolean(compute='_compute_edition_is_pro')
    # Write-only secret inputs: never read back (the compute always returns an empty value).
    client_secret_input = fields.Char(string='Client secret', compute='_compute_secret_inputs',
                                      inverse='_inverse_client_secret', groups='base.group_system')
    secret_state = fields.Char(string='Credentials', compute='_compute_secret_state')

    # ------------------------------------------------------------------ computes
    def _compute_counts(self):
        Job = self.env['elaf.cloud.job'].sudo()
        File = self.env['elaf.cloud.file'].sudo()
        for account in self:
            account.job_pending_count = Job.search_count([('account_id', '=', account.id), ('state', '=', 'pending')])
            account.job_failed_count = Job.search_count([('account_id', '=', account.id), ('state', '=', 'failed')])
            account.file_count = File.search_count([('account_id', '=', account.id), ('state', '=', 'synced')])

    def _compute_redirect_uri(self):
        uri = self._elaf_redirect_uri()
        for account in self:
            account.redirect_uri = uri

    def _compute_edition_is_pro(self):
        is_pro = self.env['elaf.cloud.edition']._elaf_cloud_is_pro()
        for account in self:
            account.edition_is_pro = is_pro

    def _compute_secret_inputs(self):
        for account in self:
            account.client_secret_input = False

    def _inverse_client_secret(self):
        check_system(self.env)
        for account in self:
            if account.client_secret_input:
                account._elaf_set_secret(KEY_CLIENT, account.client_secret_input.strip())

    def _compute_secret_state(self):
        _ = env_gettext(self.env)
        Secret = self.env['elaf.cloud.secret'].sudo()
        for account in self:
            keys = set(Secret.search([('account_id', '=', account.id)]).mapped('key')) if account.id else set()
            parts = []
            if account.provider == 's3':
                parts.append(_("secret key set") if KEY_S3 in keys else _("secret key missing"))
            else:
                parts.append(_("client secret set") if KEY_CLIENT in keys else _("client secret missing"))
                parts.append(_("authorised") if KEY_REFRESH in keys else _("not authorised yet"))
            account.secret_state = ', '.join(parts)

    # ------------------------------------------------------------------ CRUD and limits
    @api.model
    def _elaf_redirect_uri(self):
        base = self.env['ir.config_parameter'].sudo().get_param('web.base.url') or ''
        return base.rstrip('/') + CALLBACK_PATH

    @api.model_create_multi
    def create(self, vals_list):
        Edition = self.env['elaf.cloud.edition']
        Edition._elaf_lock_limits()
        before = Edition._elaf_snapshot()
        for vals in vals_list:
            Edition._elaf_check_provider(vals.get('provider', 'gdrive'))
            if not self.env.su and set(vals) & PROTECTED_FIELDS:
                raise UserError(_("The connection state of an account is set by Cloud Documents only."))
            company = self.env['res.company'].browse(vals.get('company_id') or self.env.company.id)
            Edition._elaf_check_company(company)
        accounts = super().create(vals_list)
        for account in accounts:
            # Defaults (also a ``default_provider`` context key) are checked on the stored value.
            Edition._elaf_check_provider(account.provider)
        Edition._elaf_check_limits(before)
        return accounts

    def write(self, vals):
        Edition = self.env['elaf.cloud.edition']
        if not self.env.su and set(vals) & PROTECTED_FIELDS:
            raise UserError(_("The connection state of an account is set by Cloud Documents only."))
        if 'provider' in vals:
            Edition._elaf_check_provider(vals['provider'])
            if any(a.provider != vals['provider'] for a in self) and self.env['elaf.cloud.file'].sudo().search_count(
                    [('account_id', 'in', self.ids)]):
                raise UserError(_("The provider of an account with synced files cannot be changed. "
                                           "Create another account."))
        if 'company_id' in vals:
            Edition._elaf_check_company(self.env['res.company'].browse(vals['company_id']), exclude_ids=self.ids)
        if vals.get('active'):
            Edition._elaf_lock_limits()
        before = Edition._elaf_snapshot()
        res = super().write(vals)
        if set(vals) & {'provider', 'client_id', 'drive_id', 'root_folder_id'}:
            # Another app or storage: the stored authorisation and caches are no longer valid.
            for account in self.filtered(lambda a: a.state != 'demo'):
                if 'provider' in vals or 'client_id' in vals:
                    account._elaf_set_secret(KEY_REFRESH, False)
                    account._elaf_set_secret(KEY_ACCESS, False)
                    super(ElafCloudAccount, account).write({'state': 'draft', 'connected_as': False})
        if vals.get('active'):
            Edition._elaf_check_limits(before)
        if 'active' in vals:
            # The producers' cheap check joins the account's active flag.
            self.env.registry.clear_caches()
        return res

    def unlink(self):
        """Never hostage, but never losing the only link to a file: an account that still holds
        cloud-only files (Odoo keeps no copy of them) cannot be deleted."""
        if self.env['elaf.cloud.file'].sudo().search_count([('account_id', 'in', self.ids),
                                                             ('state', '=', 'cloud_only')]):
            raise UserError(_(
                "This account still holds cloud-only files: Odoo keeps no other copy of them and their links "
                "would stop working. Bring them back into Odoo first (folder rule, “Bring files back into "
                "Odoo”), then delete the account."))
        res = super().unlink()
        self.env.registry.clear_caches()
        return res

    # ------------------------------------------------------------------ secrets
    def _elaf_secret(self, key):
        self.ensure_one()
        return self.env['elaf.cloud.secret']._elaf_get(self, key)

    def _elaf_set_secret(self, key, value, expires_at=False):
        self.ensure_one()
        self.env['elaf.cloud.secret']._elaf_set(self, key, value, expires_at)

    def _elaf_secret_values(self):
        values = []
        for account in self:
            values.extend(self.env['elaf.cloud.secret']._elaf_values(account))
        return values

    # ------------------------------------------------------------------ adapter
    def _elaf_config(self):
        self.ensure_one()
        return {
            'root_id': (self.root_folder_id or '').strip() or False,
            'drive_id': (self.drive_id or '').strip() or False,
            'client_id': (self.client_id or '').strip(),
        }

    def _elaf_http(self, interactive=False):
        self.ensure_one()
        label = dict(PROVIDERS).get(self.provider, self.provider)
        if interactive:
            return CloudHttp(label, timeout=INTERACTIVE_TIMEOUT, max_tries=2, max_wait=5,
                             secrets=self._elaf_secret_values, translate=env_gettext(self.env))
        return CloudHttp(label, timeout=JOB_TIMEOUT, secrets=self._elaf_secret_values, translate=env_gettext(self.env))

    def _elaf_adapter(self, interactive=False):
        """The provider adapter of this account (transport only, run by the engine)."""
        self.ensure_one()
        cls = self.env['elaf.cloud.provider']._elaf_adapter_class(self.provider)
        return cls(self._elaf_config(), self._elaf_http(interactive), AccountCredentials(self))

    def _elaf_access_token(self, force=False):
        """A valid access token, refreshed when it expires or after a 401."""
        self.ensure_one()
        _ = env_gettext(self.env)
        if self.state == 'demo':
            raise CloudError('auth', _("%s is a demo account without a real connection.", self.name))
        Secret = self.env['elaf.cloud.secret']
        token, expires = Secret._elaf_get_with_expiry(self, KEY_ACCESS)
        if token and not force and expires and expires > fields.Datetime.now() + timedelta(seconds=60):
            return token
        refresh = self._elaf_secret(KEY_REFRESH)
        if not refresh:
            raise CloudError('auth', _("The account %s is not authorised yet: click Connect.", self.name))
        adapter = self._elaf_adapter(interactive=self.env.context.get('elaf_cloud_interactive', False))
        tokens = adapter.refresh(refresh, self.client_id, self._elaf_secret(KEY_CLIENT))
        self._elaf_store_tokens(tokens)
        return tokens['access_token']

    def _elaf_store_tokens(self, tokens):
        """Store refreshed tokens. Inside a queue job they are also kept aside, so that they are
        stored again if the job's savepoint is rolled back (no lost refresh)."""
        self.ensure_one()
        sink = self.env.context.get('elaf_cloud_token_sink')
        if sink is not None:
            sink[self.id] = dict(tokens)
        expires = fields.Datetime.now() + timedelta(seconds=max(60, int(tokens.get('expires_in') or 3600)))
        self._elaf_set_secret(KEY_ACCESS, tokens['access_token'], expires)
        if tokens.get('refresh_token'):
            self._elaf_set_secret(KEY_REFRESH, tokens['refresh_token'])

    def _elaf_mark_error(self, message):
        """Put the account in error with a translated, redacted reason (own savepoint-safe write)."""
        for account in self:
            text = redact(message, account._elaf_secret_values())[:1000]
            # sudo: the engine records the transport state of the account.
            account.sudo().write({'state': 'error', 'last_error': text})

    def _elaf_auth_message(self, exc):
        return _(
            "%(provider)s refused the stored authorisation (%(reason)s). Open the account and click Connect "
            "again.", provider=dict(PROVIDERS).get(self.provider, self.provider), reason=exc.message)

    # ------------------------------------------------------------------ actions
    def _elaf_check_credentials_access(self):
        check_system(self.env)
        check_access(self, 'write')

    def _elaf_throttle(self):
        """Server-side rate limit of interactive network calls (Test connection, Connect)."""
        self.ensure_one()
        now = fields.Datetime.now()
        if self.last_test_at and self.last_test_at > now - timedelta(seconds=TEST_THROTTLE_SECONDS):
            raise UserError(_("Please wait a few seconds before trying again."))
        # Locks the row: two simultaneous clicks are serialised and the second one is refused.
        self.flush_recordset()
        self.env.cr.execute("SELECT id FROM elaf_cloud_account WHERE id = %s FOR NO KEY UPDATE", (self.id,))
        self.sudo().write({'last_test_at': now})

    def action_oauth_connect(self):
        """Start the OAuth authorisation code flow with PKCE (spec §2)."""
        self.ensure_one()
        self._elaf_check_credentials_access()
        _ = env_gettext(self.env)
        if self.state == 'demo':
            raise UserError(_("A demo account cannot be connected. Create a real account."))
        cls = self.env['elaf.cloud.provider']._elaf_adapter_class(self.provider)
        if not cls.oauth:
            raise UserError(_("This provider uses access keys: enter them and click Test connection."))
        if not (self.client_id or '').strip() or not self._elaf_secret(KEY_CLIENT):
            raise UserError(_("Enter the client ID and the client secret of your own app registration first."))
        self._elaf_throttle()
        state = new_state()
        verifier, challenge = new_pkce()
        self.env['elaf.cloud.oauth.state']._elaf_issue(self, state, verifier)
        adapter = self._elaf_adapter(interactive=True)
        url = adapter.authorize_url(self.client_id.strip(), self._elaf_redirect_uri(), state, challenge)
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'self'}

    def _elaf_oauth_finish(self, code, state_rec):
        """Exchange the code (bounded by the 20 s timeout) and store the tokens. Called by the
        callback controller after the state was validated for the current user."""
        self.ensure_one()
        self._elaf_check_credentials_access()
        adapter = self._elaf_adapter(interactive=True)
        tokens = adapter.exchange_code(code, self._elaf_redirect_uri(), state_rec.verifier,
                                       self.client_id.strip(), self._elaf_secret(KEY_CLIENT))
        if not tokens.get('refresh_token') and not self._elaf_secret(KEY_REFRESH):
            raise CloudError('auth', _("The provider returned no refresh token. Remove the app's access "
                                                "in your account settings and connect again."))
        self._elaf_store_tokens(tokens)
        who = False
        try:
            who = adapter.test()
        except CloudError as exc:
            _logger.info("Cloud account %s connected, identity check failed: %s", self.id, exc.kind)
        self.sudo().write({'state': 'connected', 'last_error': False, 'connected_as': who or False})
        self.env['elaf.cloud.log']._elaf_log({'account_id': self.id, 'event': 'connected',
                                              'message': _("Account authorised.")})
        return True

    def action_test_connection(self):
        self.ensure_one()
        self._elaf_check_credentials_access()
        _ = env_gettext(self.env)
        if self.state == 'demo':
            raise UserError(_("A demo account has no real connection to test."))
        self._elaf_throttle()
        adapter = self.with_context(elaf_cloud_interactive=True)._elaf_adapter(interactive=True)
        try:
            who = adapter.test()
            quota = adapter.quota()
        except CloudError as exc:
            message = self._elaf_auth_message(exc) if exc.kind == 'auth' else exc.message
            self._elaf_mark_error(message)
            return self._elaf_notify(_("Connection failed"), redact(message, self._elaf_secret_values()), 'danger')
        vals = {'state': 'connected', 'last_error': False, 'connected_as': who or False}
        if quota:
            vals.update(quota_used=quota['used'], quota_total=quota.get('total') or 0,
                        quota_checked_at=fields.Datetime.now())
        self.sudo().write(vals)
        return self._elaf_notify(_("Connection works"), _("Connected as %s.", who), 'success')

    def action_disconnect(self):
        self.ensure_one()
        self._elaf_check_credentials_access()
        for key in (KEY_REFRESH, KEY_ACCESS):
            self._elaf_set_secret(key, False)
        self.sudo().write({'state': 'draft' if self.state != 'demo' else 'demo', 'connected_as': False})
        return True

    def _elaf_notify(self, title, message, kind):
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': title, 'message': message, 'type': kind, 'sticky': kind == 'danger',
                           'next': {'type': 'ir.actions.act_window_close'}}}

    def action_open_jobs(self):
        self.ensure_one()
        check_manager(self.env)
        action = self.env['ir.actions.act_window']._for_xml_id('elaf_cloud_docs_lite.action_cloud_job')
        action['domain'] = [('account_id', '=', self.id)]
        return action

    def action_open_files(self):
        self.ensure_one()
        check_manager(self.env)
        action = self.env['ir.actions.act_window']._for_xml_id('elaf_cloud_docs_lite.action_cloud_file')
        action['domain'] = [('account_id', '=', self.id)]
        return action
