"""Literal-only domains for folder rules, validated like Dashboard Studio's engine (spec §3).

A rule domain is parsed with ``ast.literal_eval`` (no Python evaluation), every leaf is a
(field path, operator, literal) triple, and every field of the path is checked with
``fields_get`` of the model *as the user saving the rule*: unknown, unreadable, sensitive or
non-searchable fields are refused, and relations through denied models too.
"""
import ast
import fnmatch
import re

from odoo import fields
from odoo.exceptions import AccessError, UserError

DENY_PATTERNS = (
    'ir.*', 'base', 'base.*', 'base_import.*', 'bus.*', 'auth_*', 'auth.*', 'iap.*', 'res.users*',
    'res.device*', 'res.config*', 'res.groups*', 'change.password.*', 'mail.*', 'discuss.*', 'sms.*',
    'fetchmail.*', 'web_editor.*', 'web_tour.*', 'html_editor.*', 'digest.*', 'portal.*', 'privacy.*',
    'onboarding.*', 'report.*', 'payment.provider', 'payment.token', 'account.online.*', 'certificate.*',
    'google.*', 'microsoft.*', 'spreadsheet.*', 'publisher_warranty.*', 'elaf.cloud.*', 'rule.*',
    'decimal.precision', 'avatar.*', 'res.lang', 'res.currency.rate',
)
SENSITIVE_FIELD_RE = re.compile(
    r'(password|passwd|secret|token|api_key|apikey|signup|totp|oauth|private_key|credential)', re.I)
LOGIC_OPERATORS = ('&', '|', '!')
LEAF_OPERATORS = (
    '=', '!=', '<>', '>', '>=', '<', '<=', 'in', 'not in', 'like', 'not like', 'ilike',
    'not ilike', '=like', '=ilike', 'child_of', 'parent_of', 'any', 'not any',
)
MAX_DOMAIN_LENGTH = 4000
PATH_RE = re.compile(r'[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*){0,4}')


def is_denied(model_name):
    return any(fnmatch.fnmatchcase(model_name, pat) for pat in DENY_PATTERNS)


def model_allowed(env, model_name):
    """True when ``env.user`` may use ``model_name`` in a rule."""
    if not model_name or model_name not in env:
        return False
    Model = env[model_name]
    if Model._transient or Model._abstract or not Model._auto:
        return False
    if is_denied(model_name):
        return False
    return Model.has_access('read')


def check_model(env, model_name):
    if not model_allowed(env, model_name):
        raise AccessError(env._(
            "The model “%s” cannot be used by a folder rule (unknown, technical or not readable by you).",
            model_name or ''))
    return env[model_name]


def readable_fields(env, model_name):
    desc = env[model_name].fields_get(attributes=['type', 'string', 'relation', 'searchable'])
    return {name: d for name, d in desc.items() if not SENSITIVE_FIELD_RE.search(name)}


def check_path(env, model_name, path):
    if not PATH_RE.fullmatch(path or ''):
        raise UserError(env._("“%s” is not a valid field path.", path))
    current = model_name
    parts = path.split('.')
    comodel = None
    for index, fname in enumerate(parts):
        if fname == 'id':
            if index != len(parts) - 1:
                raise UserError(env._("“%s” is not a valid field path.", path))
            return None
        readable = readable_fields(env, current)
        if fname not in readable:
            raise AccessError(env._("The field “%(field)s” does not exist on “%(model)s” or you may not read it.",
                                    field=fname, model=current))
        if not readable[fname].get('searchable', True):
            raise UserError(env._("The field “%s” cannot be used in a filter.", fname))
        relation = readable[fname].get('relation')
        comodel = None
        if relation:
            if not model_allowed(env, relation) and relation not in ('res.users', 'res.company', 'res.partner'):
                raise AccessError(env._("The filter uses “%s”, whose records are not available to you.", path))
            if not env[relation].has_access('read'):
                raise AccessError(env._("The filter uses “%s”, whose records are not available to you.", path))
            comodel = relation
        if index < len(parts) - 1:
            if not relation:
                raise UserError(env._("“%s” is not a valid field path.", path))
            current = relation
    return comodel


def _validate_value(env, value, depth=0):
    if depth > 2:
        raise UserError(env._("The filter contains nested values that are not allowed."))
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        if len(value) > 1000:
            raise UserError(env._("A value list of the filter is too long."))
        return [_validate_value(env, v, depth + 1) for v in value]
    raise UserError(env._("The filter contains a value that is not allowed."))


def _check_leaf_value(env, model_name, path, operator, value):
    """Odoo 18 sends a domain value to PostgreSQL as given (19 converts it to the field type first):
    a value that does not fit a date, number or boolean field would fail in SQL and abort the
    transaction. Refuse it here, before any SQL runs."""
    if operator not in ('=', '!=', '<>', '>', '>=', '<', '<=', 'in', 'not in'):
        return
    Model = env[model_name]
    field = None
    for fname in path.split('.'):
        field = Model._fields.get(fname)
        if field is None:
            return
        if field.relational:
            Model = env[field.comodel_name]
    if field is None or field.type not in ('date', 'datetime', 'integer', 'float', 'monetary', 'boolean'):
        return
    if path.split('.')[-1] == 'id' or field.type in ('integer', 'float', 'monetary'):
        kind = 'number'
    else:
        kind = field.type
    for item in (value if isinstance(value, list) else [value]):
        if item is None or item is False or (item is True and kind == 'boolean'):
            continue
        try:
            if kind == 'boolean':
                ok = item in (0, 1)
            elif kind in ('date', 'datetime'):
                ok = isinstance(item, str)
                if ok:
                    if kind == 'date':
                        fields.Date.to_date(item)
                    else:
                        fields.Datetime.to_datetime(item)
            elif isinstance(item, bool) or not isinstance(item, (int, float, str)):
                ok = False
            else:
                ok = True
                if isinstance(item, str):
                    float(item)
        except (ValueError, TypeError, OverflowError):
            ok = False
        if not ok:
            raise UserError(env._("The value %(value)s does not fit the field “%(field)s”.",
                                  value=repr(item), field=path))


def validate_domain(env, model_name, domain, depth=0):
    if depth > 3:
        raise UserError(env._("The filter is nested too deeply."))
    if len(domain) > 100:
        raise UserError(env._("The filter has too many conditions."))
    result = []
    for element in domain:
        if isinstance(element, str):
            if element not in LOGIC_OPERATORS:
                raise UserError(env._("Unknown operator “%s” in the filter.", element))
            result.append(element)
            continue
        if not isinstance(element, (list, tuple)) or len(element) != 3:
            raise UserError(env._("Each condition of the filter must be (field, operator, value)."))
        path, operator, value = element
        if not isinstance(path, str) or not isinstance(operator, str):
            raise UserError(env._("Each condition of the filter must be (field, operator, value)."))
        operator = operator.lower()
        if operator not in LEAF_OPERATORS:
            raise UserError(env._("The operator “%s” is not allowed in a filter.", operator))
        comodel = check_path(env, model_name, path)
        if operator in ('any', 'not any'):
            if not comodel or not isinstance(value, (list, tuple)):
                raise UserError(env._("“any” needs a relational field and a list of conditions."))
            value = validate_domain(env, comodel, list(value), depth + 1)
        else:
            value = _validate_value(env, value)
            _check_leaf_value(env, model_name, path, operator, value)
        result.append([path, operator, value])
    return result


def parse_domain(env, model_name, text):
    """Parse and validate a rule domain (a string). Returns a list."""
    text = (text or '').strip()
    if not text:
        return []
    if len(text) > MAX_DOMAIN_LENGTH:
        raise UserError(env._("The filter is too long."))
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        raise UserError(env._(
            "The filter is not a valid domain: only a list of conditions with literal values is accepted, "
            "for example [(\"state\", \"=\", \"sale\")]."))
    if isinstance(value, tuple):
        value = list(value)
    if not isinstance(value, list):
        raise UserError(env._("The filter must be a list of conditions."))
    return validate_domain(env, model_name, value)
