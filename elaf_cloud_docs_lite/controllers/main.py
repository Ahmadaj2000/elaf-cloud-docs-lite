"""OAuth callback and the download of cloud-only files (spec §2, §3, §7)."""
import logging

from markupsafe import Markup, escape
from werkzeug.exceptions import NotFound
from werkzeug.utils import redirect

from odoo import http
from odoo.exceptions import AccessError, UserError
from odoo.http import request

from ..models.cloud_account import CALLBACK_PATH
from ..models.cloud_http import CloudError, redact
from ..models.cloud_compat import _, env_gettext, check_access

_logger = logging.getLogger(__name__)


def _page(title, message, link=None):
    """A minimal HTML page; every dynamic part is escaped."""
    body = Markup(
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>%s</title></head>'
        '<body style="font-family:sans-serif;max-width:640px;margin:40px auto;color:#1F2933">'
        '<h1 style="font-size:22px">%s</h1><p>%s</p>%s</body></html>') % (
        escape(title), escape(title), escape(message),
        Markup('<p><a href="%s">%s</a></p>') % (escape(link[0]), escape(link[1])) if link else '')
    return request.make_response(str(body), headers=[('Content-Type', 'text/html; charset=utf-8'),
                                                       ('Cache-Control', 'no-store')])


class ElafCloudController(http.Controller):

    @http.route(CALLBACK_PATH, type='http', auth='user', methods=['GET'], sitemap=False)
    def elaf_cloud_oauth_callback(self, state=None, code=None, error=None, error_description=None, **kw):
        env = request.env
        _ = env_gettext(env)
        title = _("Cloud Documents")
        record, problem = env['elaf.cloud.oauth.state']._elaf_consume(state)
        if problem:
            return _page(title, problem, ('/web', _("Back to Odoo")))
        # The state is single-use even if the exchange below fails and rolls back: the "used" mark
        # is committed before the code is sent to the provider.
        request.env.cr.commit()
        account = record.account_id.with_user(env.user)
        back = ('/web#action=elaf_cloud_docs_lite.action_cloud_account&model=elaf.cloud.account&view_type=form&id=%s' % account.id, _("Back to the account"))
        if error:
            return _page(title, _("The provider refused the authorisation: %s", (error_description or error)[:200]),
                         back)
        if not code:
            return _page(title, _("The provider returned no authorisation code."), back)
        try:
            account._elaf_oauth_finish(code, record)
        except CloudError as exc:
            request.env.cr.rollback()
            message = redact(exc.message, account.sudo()._elaf_secret_values())
            return _page(title, _("The connection failed: %s", message), back)
        except (AccessError, UserError) as exc:
            request.env.cr.rollback()
            return _page(title, str(exc.args[0] if exc.args else exc), back)
        # Odoo 14 has no request.redirect(local=True): back[0] is a local path built above.
        return redirect(back[0], 303)

    @http.route('/elaf_cloud/file/<int:file_id>', type='http', auth='user', methods=['GET'], sitemap=False)
    def elaf_cloud_file(self, file_id, **kw):
        """Download a cloud-only file: the viewer must be allowed to read the attachment (and so the
        record); the content is fetched from the cloud with the account's credentials."""
        env = request.env
        file = env['elaf.cloud.file'].sudo().browse(file_id).exists()
        if not file or not file.attachment_id or not file.cloud_id:
            raise NotFound()
        attachment = file.attachment_id.with_user(env.user)
        try:
            check_access(attachment, 'read')
        except AccessError:
            raise NotFound()
        if file.account_id.state == 'demo':
            # Demo data: never contact a provider for a demo account.
            return _page(_("Cloud Documents"), _("This file belongs to a demo account without a real "
                                                         "connection: there is no cloud copy to download."))
        try:
            chunks = file.account_id._elaf_adapter(interactive=True).download(file.cloud_id)
        except (CloudError, UserError) as exc:
            _logger.info("Cloud-only download of file %s failed: %s", file.id, getattr(exc, 'kind', 'user_error'))
            return _page(_("Cloud Documents"), _("The file could not be fetched from the cloud right now. "
                                                         "Try again later."))
        name = attachment.sudo().name or 'file'
        headers = [
            ('Content-Type', attachment.sudo().mimetype or 'application/octet-stream'),
            ('Content-Disposition', http.content_disposition(name)),
            ('Cache-Control', 'private, no-store'),
            ('X-Content-Type-Options', 'nosniff'),
        ]
        return request.make_response(chunks, headers=headers)
