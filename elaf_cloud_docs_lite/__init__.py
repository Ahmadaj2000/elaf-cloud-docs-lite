from . import controllers
from . import models

# Outside the module prefix on purpose: kept when the module is uninstalled, so that reinstalling
# it does not reset the cumulative usage counter.
FLOOR_PARAM = 'elaf_cloud_usage.files_floor'


def post_init_hook(cr, registry=None):
    """Seed the cumulative usage counter from the floor kept by a previous uninstall."""
    env = _hook_env(cr, registry)
    from .models.cloud_edition import USAGE_FILES
    try:
        floor = int(env['ir.config_parameter'].sudo().get_param(FLOOR_PARAM) or 0)
    except ValueError:
        floor = 0
    if floor > 0:
        env['elaf.cloud.usage']._elaf_row(USAGE_FILES)
        env.cr.execute("UPDATE elaf_cloud_usage SET used = GREATEST(used, %s) WHERE key = %s", (floor, USAGE_FILES))


def uninstall_hook(cr, registry=None):
    """Refuse while cloud-only files exist (Odoo keeps no copy of them and their sync rows, the only
    link to the cloud copy, would be dropped). Then remove the system parameters written outside
    the data files and keep the usage floor. Nothing is deleted in the cloud."""
    env = _hook_env(cr, registry)
    from odoo.exceptions import UserError
    from odoo.addons.elaf_cloud_docs_lite.models.cloud_compat import _
    from .models.cloud_edition import USAGE_FILES
    if env['elaf.cloud.file'].sudo().search_count([('state', '=', 'cloud_only')]):
        raise UserError(_(
            "Cloud-only files exist: Odoo keeps no other copy of them and uninstalling would break their links "
            "for good. Bring them back into Odoo first (folder rule, “Bring files back into Odoo”), then "
            "uninstall."))
    env.cr.execute("SELECT used FROM elaf_cloud_usage WHERE key = %s", (USAGE_FILES,))
    row = env.cr.fetchone()
    Param = env['ir.config_parameter'].sudo()
    try:
        floor = int(Param.get_param(FLOOR_PARAM) or 0)
    except ValueError:
        floor = 0
    if row and row[0] > floor:
        Param.set_param(FLOOR_PARAM, str(row[0]))
    Param.search([('key', '=like', 'elaf_cloud_docs_lite.%')]).unlink()


def _hook_env(cr_or_env, registry=None):
    """Odoo 15/16 calls the hooks with ``(cr, registry)``; the tests call them with an environment."""
    if registry is None:
        return cr_or_env
    from odoo import SUPERUSER_ID, api
    return api.Environment(cr_or_env, SUPERUSER_ID, {})
