"""Secrets and OAuth states (spec §2).

Both models have NO access right for any group: they are reached only by the engine, through
``sudo()``, after its own checks. Their value fields also carry ``groups="base.group_system"``.
So a client secret, a refresh or access token, an S3 secret key or a PKCE verifier never appears
in a read, search_read, onchange, export or session payload. Uninstalling the module drops the
tables (spec §7).
"""
import hashlib
from datetime import timedelta

from odoo import api, fields, models
from .cloud_compat import _, env_gettext

STATE_TTL_MINUTES = 10


def state_hash(value):
    return hashlib.sha256((value or '').encode('utf-8')).hexdigest()


class ElafCloudSecret(models.Model):
    _name = 'elaf.cloud.secret'
    _description = 'Cloud Documents secret (internal)'
    _log_access = False

    account_id = fields.Many2one('elaf.cloud.account', required=True, ondelete='cascade', index=True)
    key = fields.Char(required=True)
    value = fields.Char(groups='base.group_system', prefetch=False)
    expires_at = fields.Datetime()

    _sql_constraints = [('account_key_uniq', 'unique(account_id, key)', 'One secret per key and account.')]

    @api.model
    def _elaf_get(self, account, key):
        rec = self.sudo().search([('account_id', '=', account.id), ('key', '=', key)], limit=1)
        return rec.value if rec else False

    @api.model
    def _elaf_get_with_expiry(self, account, key):
        rec = self.sudo().search([('account_id', '=', account.id), ('key', '=', key)], limit=1)
        return (rec.value, rec.expires_at) if rec else (False, False)

    @api.model
    def _elaf_set(self, account, key, value, expires_at=False):
        rec = self.sudo().search([('account_id', '=', account.id), ('key', '=', key)], limit=1)
        if not value:
            rec.unlink()
            return
        if rec:
            rec.write({'value': value, 'expires_at': expires_at})
        else:
            self.sudo().create({'account_id': account.id, 'key': key, 'value': value, 'expires_at': expires_at})

    @api.model
    def _elaf_values(self, account):
        """Every secret string of an account (for redaction)."""
        return [v for v in self.sudo().search([('account_id', '=', account.id)]).mapped('value') if v]


class ElafCloudOauthState(models.Model):
    """One pending OAuth authorisation: random ``state`` (stored as a hash), the initiating user
    and account, the PKCE verifier, a 10-minute expiry, single use."""
    _name = 'elaf.cloud.oauth.state'
    _description = 'Cloud Documents OAuth state (internal)'

    state_hash = fields.Char(required=True, index=True)
    user_id = fields.Many2one('res.users', required=True, ondelete='cascade')
    account_id = fields.Many2one('elaf.cloud.account', required=True, ondelete='cascade')
    verifier = fields.Char(groups='base.group_system', prefetch=False)
    expires_at = fields.Datetime(required=True)
    used_at = fields.Datetime()

    @api.model
    def _elaf_issue(self, account, state, verifier):
        return self.sudo().create({
            'state_hash': state_hash(state), 'user_id': self.env.uid, 'account_id': account.id,
            'verifier': verifier, 'expires_at': fields.Datetime.now() + timedelta(minutes=STATE_TTL_MINUTES),
        })

    @api.model
    def _elaf_consume(self, state):
        """Validate and burn a state for the current user. Returns (record, error_message).

        The state is marked used whatever the outcome (single use, also after a failure)."""
        _ = env_gettext(self.env)
        if not state or len(state) > 200:
            return self.browse(), _("The authorisation request is missing or invalid.")
        self.sudo().flush_model()
        self.env.cr.execute("SELECT id FROM elaf_cloud_oauth_state WHERE state_hash = %s FOR UPDATE",
                            (state_hash(state),))
        row = self.env.cr.fetchone()
        if not row:
            return self.browse(), _("This authorisation request is unknown. Start again from the account.")
        rec = self.sudo().browse(row[0])
        if rec.used_at:
            return self.browse(), _("This authorisation request was already used. Start again from the account.")
        rec.used_at = fields.Datetime.now()
        if rec.user_id.id != self.env.uid:
            return self.browse(), _("This authorisation was started by another user. Start it again yourself.")
        if rec.expires_at < fields.Datetime.now():
            return self.browse(), _("This authorisation request expired (10 minutes). Start again from the account.")
        return rec, None

    @api.autovacuum
    def _gc_expired(self):
        limit = fields.Datetime.now() - timedelta(days=1)
        self.sudo().search([('expires_at', '<', limit)]).unlink()
