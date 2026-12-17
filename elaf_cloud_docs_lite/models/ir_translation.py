"""Odoo 14 only: web client terms shadowed by another module's code term.

Odoo 14 keeps one ``code`` translation per (language, source text). When a short term of the
Cloud Documents templates (``Refresh``, ``Status``, ``Size``...) was already imported from Python
code (by another module, or by Cloud Documents itself), our web row is skipped at install and the
other row, not marked ``openerp-web``, is never sent to the web client: the term stays in English
on the dashboard. The web terms of the Cloud Documents modules are therefore completed from their
own .po files (same fix as Cash Flow 14 and Dashboard Studio 14).
"""
import os

from babel.messages import pofile

from odoo import api, models, tools
from odoo.modules.module import get_module_path

CLOUD_MODULES = ('elaf_cloud_docs_lite', 'elaf_cloud_docs')


class IrTranslation(models.Model):
    _inherit = 'ir.translation'

    @api.model
    @tools.ormcache('module', 'lang')
    def _elaf_cloud_web_terms(self, module, lang):
        path = get_module_path(module)
        if not path or not lang:
            return ()
        for code in (lang, lang.split('_')[0]):
            fname = os.path.join(path, 'i18n', '%s.po' % code)
            if os.path.isfile(fname):
                with open(fname, 'rb') as fobj:
                    catalog = pofile.read_po(fobj)
                return tuple(
                    (msg.id, msg.string) for msg in catalog
                    if msg.id and msg.string and isinstance(msg.id, str)
                    and 'openerp-web' in msg.auto_comments)
        return ()

    @api.model
    def get_translations_for_webclient(self, mods, lang):
        translations_per_module, lang_params = super().get_translations_for_webclient(mods, lang)
        lang = lang or self._context.get('lang')
        installed = set(mods or []) or set(self.env['ir.module.module'].sudo().search(
            [('name', 'in', CLOUD_MODULES), ('state', '=', 'installed')]).mapped('name'))
        for module in CLOUD_MODULES:
            if module not in installed:
                continue
            entry = translations_per_module.setdefault(module, {'messages': []})
            known = {m['id'] for m in entry['messages']}
            entry['messages'].extend(
                {'id': src, 'string': value}
                for src, value in self._elaf_cloud_web_terms(module, lang) if src not in known)
        return translations_per_module, lang_params
