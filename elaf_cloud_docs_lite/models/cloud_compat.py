"""Odoo 14/15 equivalents of the 18+/19 APIs used by Cloud Documents (same code on both series;
Odoo 14 adds ``trigger_cron``).

* ``_``: the 19.0 code translates with ``self.env._`` / ``env._`` (the environment's language). Odoo 15
  has no ``Environment._``; this ``_`` finds the environment in the caller's frame (``env`` or
  ``self.env``) and translates with its language from the ``code`` translations of ``ir.translation``
  (what Odoo 15's own ``_`` reads). It is named ``_`` so that the Odoo 15 translation export extracts
  the strings.
* ``env_gettext(env)``: the same, bound to an environment (passed to the HTTP client).
* ``check_access`` / ``has_access`` / ``filtered_access``: Odoo 15 has ``check_access_rights`` and
  ``check_access_rule`` only; same meaning as the 18+ record methods.
"""
import inspect

from odoo import api
from odoo.exceptions import AccessError
from odoo.modules import get_resource_from_path

_MAX_FRAMES = 4


def _module_of(frame):
    try:
        info = get_resource_from_path(inspect.getfile(frame))
    except Exception:       # noqa: BLE001 - translation must never break the caller
        info = None
    return info[0] if info else 'base'


def _env_of(frame):
    depth = 0
    while frame is not None and depth < _MAX_FRAMES:
        env = frame.f_locals.get('env')
        if isinstance(env, api.Environment):
            return env
        owner = frame.f_locals.get('self')
        env = getattr(owner, 'env', None)
        if isinstance(env, api.Environment):
            return env
        frame = frame.f_back
        depth += 1
    try:
        from odoo.http import request
        return request.env if request else None
    except RuntimeError:
        return None


def _translate(env, module, source, args, kwargs):
    translation = source
    lang = env.lang if env is not None else None
    if lang and lang != 'en_US':
        try:
            # Odoo 15: code terms live in ir.translation (type 'code'), read as superuser like
            # Odoo's own ``_`` (cached by ``_get_source``).
            translation = env(su=True)['ir.translation']._get_source(None, ('code',), lang, source) or source
        except Exception:       # noqa: BLE001
            translation = source
    if args or kwargs:
        try:
            return translation % (args or kwargs)
        except (TypeError, ValueError, KeyError):
            return source % (args or kwargs)
    return translation


def _(source, *args, **kwargs):
    frame = inspect.currentframe().f_back
    try:
        return _translate(_env_of(frame), _module_of(frame), source, args, kwargs)
    finally:
        del frame


def env_gettext(env):
    """A translation function bound to ``env`` (the module is the caller's, as for ``_``)."""
    def gettext(source, *args, **kwargs):
        frame = inspect.currentframe().f_back
        try:
            return _translate(env, _module_of(frame), source, args, kwargs)
        finally:
            del frame
    return gettext


def check_access(records, operation):
    """Access rights, then record rules (raises AccessError), as ``records.check_access`` on 18+.
    Attachments: Odoo 15 checks the access to their record in ``ir.attachment.check``."""
    records.check_access_rights(operation)
    if records._name == 'ir.attachment':
        records.check(operation)
    else:
        records.check_access_rule(operation)


def has_access(records, operation):
    """True when ``check_access`` would not raise."""
    if not records.check_access_rights(operation, raise_exception=False):
        return False
    try:
        check_access(records, operation)
    except AccessError:
        return False
    return True


def filtered_access(records, operation):
    """The records of ``records`` the current user may access (``_filtered_access`` on 18+)."""
    if not records.check_access_rights(operation, raise_exception=False):
        return records.browse()
    return records._filter_access_rules(operation)


def search_nulls_first(records, domain, field, limit=None):
    """``records.search(domain, order='<field> asc nulls first, id', limit=limit)``: the Odoo 15/16 ORM
    refuses ``nulls first`` in an order (17+ accepts it), so the order is set on the query itself.
    Same domain handling and record rules as ``search``."""
    model = records.browse()
    model.check_access_rights('read')
    model._flush_search(domain, order='%s, id' % field)
    query = model._where_calc(domain)
    model._apply_ir_rules(query, 'read')
    table = model._table
    query.order = '"%s"."%s" ASC NULLS FIRST, "%s"."id"' % (table, field, table)
    query.limit = limit
    query_str, params = query.select('"%s"."id"' % table)
    model.env.cr.execute(query_str, params)
    return model.browse([row[0] for row in model.env.cr.fetchall()])


def trigger_cron(cron):
    """``cron._trigger()`` (Odoo 15+): run the cron as soon as possible. Odoo 14 has no cron
    triggers: the next call is brought forward to now (the cron threads poll every minute). The row
    is skipped when a cron worker holds it (the queue is running right now), so a user request never
    waits for a running queue."""
    cron = cron.sudo()
    cr = cron.env.cr
    cr.execute("SELECT id FROM ir_cron WHERE id = %s AND active AND nextcall > (now() at time zone 'UTC') "
               "FOR UPDATE SKIP LOCKED", [cron.id])
    if cr.fetchone():
        cr.execute("UPDATE ir_cron SET nextcall = (now() at time zone 'UTC') WHERE id = %s", [cron.id])
        cron.invalidate_cache(['nextcall'], cron.ids)
