"""Deterministic file and folder names for each provider (spec §3 and §7).

The same input always gives the same output: forbidden characters become ``_``, white space is
collapsed, leading/trailing spaces and trailing dots are removed, reserved names get a ``_``
prefix, and long names are cut (keeping the extension). Python 3.7 compatible.
"""
import re
import unicodedata

# Characters refused by at least one provider (OneDrive/SharePoint is the strictest).
FORBIDDEN = {
    'gdrive': '/\\',
    'onedrive': '"*:<>?/\\|#%',
    'dropbox': '/\\<>:"|?*',
    's3': '/\\{}^%`[]"<>~#|',
}
MAX_LENGTH = {'gdrive': 255, 'onedrive': 255, 'dropbox': 255, 's3': 200}
RESERVED = {
    'onedrive': {'con', 'prn', 'aux', 'nul', 'com0', 'com1', 'com2', 'com3', 'com4', 'com5', 'com6', 'com7',
                 'com8', 'com9', 'lpt0', 'lpt1', 'lpt2', 'lpt3', 'lpt4', 'lpt5', 'lpt6', 'lpt7', 'lpt8', 'lpt9',
                 '.lock', 'desktop.ini', '_vti_', 'forms'},
    'dropbox': {'desktop.ini', 'thumbs.db', '.ds_store', 'icon\r', '.dropbox', '.dropbox.attr'},
    'gdrive': set(),
    's3': {'.', '..'},
}
MAX_SEGMENTS = 6


def _strip_controls(text):
    return ''.join(ch for ch in text if unicodedata.category(ch)[0] != 'C')


def sanitize(name, provider='gdrive', fallback='untitled'):
    """A safe single path segment for ``provider``."""
    text = unicodedata.normalize('NFC', str(name or ''))
    text = _strip_controls(text)
    forbidden = FORBIDDEN.get(provider, FORBIDDEN['onedrive'])
    text = ''.join('_' if ch in forbidden else ch for ch in text)
    text = re.sub(r'\s+', ' ', text).strip()
    text = text.rstrip('. ').strip()
    if provider == 'onedrive' and '_vti_' in text.lower():
        text = text.replace('_vti_', '_vti-').replace('_VTI_', '_VTI-')
    if not text:
        text = fallback
    stem = text.rsplit('.', 1)[0].lower() if '.' in text[1:] else text.lower()
    if text.lower() in RESERVED.get(provider, set()) or (provider == 'onedrive' and stem in RESERVED['onedrive']):
        text = '_' + text
    limit = MAX_LENGTH.get(provider, 255)
    if len(text.encode('utf-8')) > limit:
        text = _cut(text, limit)
    return text


def _cut(text, limit):
    """Cut to ``limit`` UTF-8 bytes, keeping a short extension."""
    ext = ''
    if '.' in text[1:]:
        base, dot_ext = text.rsplit('.', 1)
        if 0 < len(dot_ext) <= 10:
            ext = '.' + dot_ext
            text = base
    budget = limit - len(ext.encode('utf-8'))
    out = ''
    for ch in text:
        if len((out + ch).encode('utf-8')) > budget:
            break
        out += ch
    return out.rstrip('. ') + ext


def _clean(text, provider):
    """The character rules of :func:`sanitize` without trimming, reserved names or length."""
    text = unicodedata.normalize('NFC', str(text or ''))
    text = _strip_controls(text)
    forbidden = FORBIDDEN.get(provider, FORBIDDEN['onedrive'])
    text = ''.join('_' if ch in forbidden else ch for ch in text)
    return re.sub(r'\s+', ' ', text)


def _cut_bytes(text, budget):
    out = ''
    for ch in text:
        if len((out + ch).encode('utf-8')) > budget:
            break
        out += ch
    return out


def sanitize_keeping(head, keep, tail, provider='gdrive'):
    """A safe segment ``head + keep + tail`` in which ``keep`` (the record id with the literal text
    around it) is never cut: a long name can never end up equal to another record's folder name.

    Names that fit are exactly :func:`sanitize` of the whole text (stable folder names); only an
    over-long text is cut, in ``head`` first, then in ``tail``."""
    limit = MAX_LENGTH.get(provider, 255)
    whole = head + keep + tail
    cleaned = _clean(whole, provider).strip().rstrip('. ').strip()
    if len(cleaned.encode('utf-8')) <= limit:
        return sanitize(whole, provider)
    head, keep, tail = _clean(head, provider), _clean(keep, provider), _clean(tail, provider)
    keep_bytes = len(keep.encode('utf-8'))
    tail = _cut_bytes(tail, max(0, (limit - keep_bytes) // 2)).rstrip('. ')
    head = _cut_bytes(head.lstrip(), max(0, limit - keep_bytes - len(tail.encode('utf-8'))))
    return _cut_bytes(head + keep + tail, limit).strip() or 'untitled'


def sanitize_path(path, provider='gdrive'):
    """Split a rendered folder path on ``/`` and sanitise each segment (at most ``MAX_SEGMENTS``:
    folder templates are refused above that, so only a base folder can be shortened here)."""
    parts = [p for p in re.split(r'/+', str(path or '')) if p.strip()]
    parts = [sanitize(p, provider) for p in parts][:MAX_SEGMENTS]
    return parts


def alternative_name(name, attachment_id, provider='gdrive'):
    """Deterministic second name when another file with the same name and a different content
    already exists in the folder: ``report (42).pdf``."""
    if '.' in name[1:]:
        base, ext = name.rsplit('.', 1)
        candidate = '%s (%s).%s' % (base, attachment_id, ext)
    else:
        candidate = '%s (%s)' % (name, attachment_id)
    return sanitize(candidate, provider)


def suffixed(name, suffix, provider='gdrive'):
    """``report.pdf`` + ``cloud copy 2026-12-14`` -> ``report (cloud copy 2026-12-14).pdf``."""
    if '.' in name[1:]:
        base, ext = name.rsplit('.', 1)
        candidate = '%s (%s).%s' % (base, suffix, ext)
    else:
        candidate = '%s (%s)' % (name, suffix)
    return sanitize(candidate, provider)
