"""Test helpers: a guard that fails any real network call, fake HTTP responses and an in-memory
Google Drive that speaks the Drive v3 requests our adapter sends. No test uses the network."""
import base64
import hashlib
import json
import re
from contextlib import ExitStack, contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import requests

from odoo.exceptions import AccessError
from odoo.tests.common import SavepointCase, new_test_user

from odoo.addons.elaf_cloud_docs_lite.models import cloud_http
from odoo.addons.elaf_cloud_docs_lite.models.cloud_edition import ElafCloudEdition


# Fake credentials (built so that no literal looks like a real secret).
CLIENT_VALUE = 'GOCSPX-' + 'CLIENT-SECRET-VALUE'


def _no_network(adapter, request, *args, **kwargs):
    host = urlparse(request.url).hostname or ''
    if host in ('127.0.0.1', 'localhost', '::1'):
        # HttpCase talks to the test server itself: allowed.
        return _REAL_SEND(adapter, request, *args, **kwargs)
    raise AssertionError("A test tried to use the real network (%s)." % host)


_REAL_SEND = requests.adapters.HTTPAdapter.send


def start_class_patcher(case_class, patcher):
    """``startClassPatcher`` of Odoo 16+ (not in Odoo 14/15): start now, stop when the class is done
    (Odoo 14 backports ``addClassCleanup`` to Python 3.7)."""
    mock = patcher.start()
    case_class.addClassCleanup(patcher.stop)
    return mock


def guard_network(case_class):
    """Fail any real HTTP call (requests' transport adapter) for the whole class."""
    start_class_patcher(case_class, patch.object(requests.adapters.HTTPAdapter, 'send', _no_network))


class FakeResponse(object):
    def __init__(self, status=200, body=None, headers=None, content=None):
        self.status_code = status
        self.headers = dict(headers or {})
        if content is None:
            content = b'' if body is None else json.dumps(body).encode('utf-8')
            if body is not None:
                self.headers.setdefault('Content-Type', 'application/json')
        self.content = content

    @property
    def text(self):
        return self.content.decode('utf-8', 'replace')

    def json(self):
        if not self.content:
            raise ValueError('empty body')
        return json.loads(self.content.decode('utf-8'))

    def iter_content(self, size=1024):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]


class Router(object):
    """Replaces ``CloudHttp._send``: records every call and dispatches to a fake server.
    ``queue`` holds forced responses returned (in order) before the fake server answers."""

    def __init__(self, server):
        self.server = server
        self.calls = []
        self.queue = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({'method': method, 'url': url, 'headers': dict(kwargs.get('headers') or {}),
                           'params': dict(kwargs.get('params') or {}), 'data': kwargs.get('data'),
                           'json': kwargs.get('json'), 'timeout': kwargs.get('timeout')})
        if self.queue:
            forced = self.queue.pop(0)
            if isinstance(forced, Exception):
                raise forced
            if forced is not None:
                return forced
        return self.server.handle(method, url, kwargs)

    def urls(self, needle=''):
        return [c['url'] for c in self.calls if needle in c['url']]


class FakeGoogle(object):
    """Just enough of Google OAuth + Drive v3 for the adapter and the engine tests."""

    FOLDER = 'application/vnd.google-apps.folder'

    def __init__(self):
        self.files = {'root': {'id': 'root', 'name': 'My Drive', 'mimeType': self.FOLDER, 'parents': [],
                               'trashed': False, 'version': 1}}
        self.seq = 0
        self.tokens = {'access': 'ya29.ACCESS-TOKEN-1', 'refresh': '1//REFRESH-TOKEN-SECRET'}
        self.token_calls = []
        self.refresh_ok = True
        self.sessions = {}
        self.change_log = []
        self.uploads = 0
        # Test switch: keep only this many bytes of the next resumable fragment (once).
        self.keep_short = None

    # ------------------------------------------------------------------ helpers
    def new_id(self):
        self.seq += 1
        return 'f%04d' % self.seq

    def add(self, name, parent='root', content=None, folder=False):
        fid = self.new_id()
        item = {'id': fid, 'name': name, 'parents': [parent], 'trashed': False, 'version': 1,
                'mimeType': self.FOLDER if folder else 'application/octet-stream',
                'modifiedTime': '2026-12-14T10:00:00.000Z'}
        if not folder:
            item['content'] = content or b''
        self.files[fid] = item
        self.change_log.append((fid, parent))
        return item

    def children(self, parent, folders=None):
        out = []
        for item in self.files.values():
            if parent in item.get('parents', []) and not item.get('trashed'):
                if folders is None or (item['mimeType'] == self.FOLDER) == folders:
                    out.append(item)
        return out

    def view(self, item):
        out = {k: v for k, v in item.items() if k != 'content'}
        if 'content' in item:
            out['size'] = str(len(item['content']))
            out['md5Checksum'] = hashlib.md5(item['content']).hexdigest()
        if item['mimeType'] == self.FOLDER:
            out['webViewLink'] = 'https://drive.google.com/drive/folders/%s' % item['id']
        else:
            out['webViewLink'] = 'https://drive.google.com/file/d/%s/view' % item['id']
        return out

    def ok(self, body, status=200, headers=None):
        return FakeResponse(status, body, headers)

    def err(self, status, message, reason=None):
        body = {'error': {'code': status, 'message': message}}
        if reason:
            body['error']['errors'] = [{'reason': reason}]
        return FakeResponse(status, body)

    # ------------------------------------------------------------------ dispatch
    def handle(self, method, url, kw):
        parsed = urlparse(url)
        params = dict(kw.get('params') or {})
        params.update({k: v[0] for k, v in parse_qs(parsed.query).items()})
        path = parsed.path
        headers = kw.get('headers') or {}
        if parsed.netloc == 'oauth2.googleapis.com':
            return self.token(kw.get('data') or {})
        if headers.get('Authorization') != 'Bearer %s' % self.tokens['access'] and 'upload_id' not in params:
            return self.err(401, 'Request had invalid authentication credentials.')
        if path == '/drive/v3/about':
            return self.ok({'user': {'emailAddress': 'drive.owner@example.com'},
                            'storageQuota': {'usage': '1048576', 'limit': '16106127360'}})
        if path == '/drive/v3/changes/startPageToken':
            return self.ok({'startPageToken': str(len(self.change_log))})
        if path == '/drive/v3/changes':
            start = int(params.get('pageToken') or 0)
            changes = [{'fileId': fid, 'removed': False, 'file': {'id': fid, 'parents': [parent]}}
                       for fid, parent in self.change_log[start:]]
            return self.ok({'changes': changes, 'newStartPageToken': str(len(self.change_log))})
        if path == '/drive/v3/files' and method == 'GET':
            return self.ok({'files': [self.view(i) for i in self.search(params.get('q', ''))]})
        if path == '/drive/v3/files' and method == 'POST':
            body = kw.get('json') or {}
            item = self.add(body['name'], body['parents'][0], folder=body.get('mimeType') == self.FOLDER)
            return self.ok(self.view(item))
        match = re.match(r'^/drive/v3/files/([^/]+)$', path)
        if match:
            return self.file_op(method, match.group(1), params, kw)
        if path.startswith('/upload/drive/v3/files'):
            return self.upload(method, path, params, kw)
        return self.err(404, 'Not found: %s' % path)

    def token(self, data):
        self.token_calls.append(dict(data))
        if data.get('grant_type') == 'refresh_token':
            if not self.refresh_ok or data.get('refresh_token') != self.tokens['refresh']:
                return FakeResponse(400, {'error': 'invalid_grant', 'error_description': 'Token has been expired or revoked.'})
            self.tokens['access'] = 'ya29.ACCESS-TOKEN-%d' % (len(self.token_calls) + 1)
            return self.ok({'access_token': self.tokens['access'], 'expires_in': 3599, 'token_type': 'Bearer'})
        if data.get('grant_type') == 'authorization_code':
            if data.get('code') != 'good-code':
                return FakeResponse(400, {'error': 'invalid_grant', 'error_description': 'Bad code.'})
            return self.ok({'access_token': self.tokens['access'], 'refresh_token': self.tokens['refresh'],
                            'expires_in': 3599})
        return FakeResponse(400, {'error': 'unsupported_grant_type'})

    def search(self, query):
        name = re.search(r"name = '((?:[^'\\]|\\.)*)'", query)
        name = name and name.group(1).replace("\\'", "'").replace('\\\\', '\\')
        parent = re.search(r"'([^']+)' in parents", query)
        parent = parent and parent.group(1)
        out = []
        for item in self.files.values():
            if item['id'] == 'root' or item.get('trashed'):
                continue
            if name is not None and item['name'] != name:
                continue
            if parent and parent not in item.get('parents', []):
                continue
            if "mimeType = '%s'" % self.FOLDER in query and item['mimeType'] != self.FOLDER:
                continue
            if "mimeType != '%s'" % self.FOLDER in query and item['mimeType'] == self.FOLDER:
                continue
            out.append(item)
        return out

    def file_op(self, method, fid, params, kw):
        item = self.files.get(fid)
        if not item:
            return self.err(404, 'File not found: %s.' % fid, 'notFound')
        if method == 'GET':
            if params.get('alt') == 'media':
                return FakeResponse(200, content=item.get('content', b''))
            return self.ok(self.view(item))
        if method == 'PATCH':
            body = kw.get('json') or {}
            if 'name' in body:
                item['name'] = body['name']
            if body.get('trashed'):
                item['trashed'] = True
            if params.get('addParents'):
                item['parents'] = [params['addParents']]
            item['version'] += 1
            self.change_log.append((fid, item['parents'][0]))
            return self.ok(self.view(item))
        if method == 'DELETE':
            del self.files[fid]
            return FakeResponse(204)
        return self.err(400, 'bad method')

    def _multipart(self, kw):
        body = kw.get('data') or b''
        ctype = (kw.get('headers') or {}).get('Content-Type', '')
        boundary = ctype.split('boundary=')[1].encode('ascii')
        parts = body.split(b'--' + boundary)
        meta = json.loads(parts[1].split(b'\r\n\r\n', 1)[1].rstrip(b'\r\n').decode('utf-8'))
        media = parts[2].split(b'\r\n\r\n', 1)[1]
        if media.endswith(b'\r\n'):
            media = media[:-2]
        return meta, media

    def upload(self, method, path, params, kw):
        self.uploads += 1
        match = re.match(r'^/upload/drive/v3/files/([^/]+)$', path)
        if params.get('uploadType') == 'multipart':
            meta, media = self._multipart(kw)
            if match:
                item = self.files[match.group(1)]
                item['content'] = media
                item['name'] = meta.get('name', item['name'])
                item['version'] += 1
            else:
                item = self.add(meta['name'], meta['parents'][0], media)
            return self.ok(self.view(item))
        if params.get('uploadType') == 'resumable' and method in ('POST', 'PATCH'):
            sid = 'S%d' % (len(self.sessions) + 1)
            self.sessions[sid] = {'meta': kw.get('json') or {}, 'data': b'',
                                  'target': match.group(1) if match else None,
                                  'size': int((kw.get('headers') or {}).get('X-Upload-Content-Length'))}
            return FakeResponse(200, headers={'Location': 'https://www.googleapis.com/upload/drive/v3/files?upload_id=%s' % sid})
        if params.get('upload_id') and method == 'PUT':
            session = self.sessions[params['upload_id']]
            crange = (kw.get('headers') or {}).get('Content-Range') or ''
            if session.get('done'):
                return self.ok(self.view(self.files[session['done']]), status=200)
            if re.match(r'^bytes \*/\d+$', crange):
                # Status query: what the session holds (Range absent when nothing yet).
                held = len(session['data'])
                return FakeResponse(308, headers={'Range': 'bytes=0-%d' % (held - 1)} if held else {})
            start = int(re.match(r'^bytes (\d+)-\d+/\d+$', crange).group(1))
            if start > len(session['data']):
                return self.err(400, 'Invalid Content-Range: bytes missing before %d.' % start)
            block = kw.get('data') or b''
            if self.keep_short is not None:
                # Simulates a server that keeps only part of one fragment (308 with a shorter Range).
                block, self.keep_short = block[:self.keep_short], None
            session['data'] = session['data'][:start] + block
            if len(session['data']) < session['size']:
                if not session['data']:
                    return FakeResponse(308)
                return FakeResponse(308, headers={'Range': 'bytes=0-%d' % (len(session['data']) - 1)})
            if session['target']:
                item = self.files[session['target']]
                item['content'] = session['data']
                item['version'] += 1
            else:
                item = self.add(session['meta']['name'], session['meta']['parents'][0], session['data'])
            session['done'] = item['id']
            return self.ok(self.view(item), status=200)
        return self.err(400, 'bad upload')


class SavepointAssertRaises:
    """Odoo 15's assertRaises: the block runs in a savepoint that is rolled back when the expected
    exception is raised (Odoo 14 only clears the environment), so a refused operation leaves nothing
    behind for the rest of the test (as in Access Studio 14)."""

    @contextmanager
    def _assertRaises(self, exception, *, msg=None):
        with ExitStack() as init:
            if hasattr(self, 'env'):
                init.enter_context(self.env.cr.savepoint())
                if issubclass(exception, AccessError):
                    self.env['base'].invalidate_cache()
            with ExitStack() as inner:
                cm = inner.enter_context(super()._assertRaises(exception, msg=msg))
                inner.push(init.pop_all())
                yield cm


class CloudCommon(SavepointAssertRaises, SavepointCase):
    # Odoo 14: TransactionCase has no class-level environment (15+: one transaction per class).
    """Users, a connected Google Drive account (fake tokens) and a rule on res.partner."""

    elaf_lite_limits = True

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        guard_network(cls)
        if not cls.elaf_lite_limits:
            start_class_patcher(cls, patch.object(ElafCloudEdition, '_elaf_caps_active', return_value=False))
            start_class_patcher(cls, patch.object(ElafCloudEdition, '_elaf_lite_limited', return_value=False))
        # Odoo 15-17 templates may have en_US inactive: env.lang would then be None.
        cls.env['res.lang']._activate_lang('en_US')
        cls.env = cls.env(context=dict(cls.env.context, lang='en_US', tz='UTC'))
        cls.company = cls.env.company
        # Clean slate (demo data of another run would count for the Lite limits).
        cls.env['elaf.cloud.rule'].with_context(active_test=False).search([]).unlink()
        cls.env['elaf.cloud.account'].with_context(active_test=False).search([]).unlink()
        cls.env.cr.execute("UPDATE elaf_cloud_usage SET used = 0 WHERE used <> 0")
        kw = {'company_id': cls.company.id, 'company_ids': [(6, 0, cls.company.ids)], 'tz': 'UTC'}
        base = 'base.group_user,base.group_partner_manager'
        cls.admin = new_test_user(cls.env, login='cloud_admin', groups=base + ',base.group_system,'
                                  'elaf_cloud_docs_lite.group_cloud_manager', **kw)
        cls.manager = new_test_user(cls.env, login='cloud_manager',
                                    groups=base + ',elaf_cloud_docs_lite.group_cloud_manager', **kw)
        cls.user = new_test_user(cls.env, login='cloud_user', groups=base + ',elaf_cloud_docs_lite.group_cloud_user', **kw)
        cls.outsider = new_test_user(cls.env, login='cloud_outsider', groups=base, **kw)
        cls.account = cls.env['elaf.cloud.account'].with_user(cls.admin).create({
            'name': 'Test Drive', 'provider': 'gdrive', 'client_id': 'client-123.apps.googleusercontent.com',
            'client_secret_input': CLIENT_VALUE})
        cls.account.sudo().write({'state': 'connected'})
        cls.account._elaf_set_secret('refresh_token', '1//REFRESH-TOKEN-SECRET')
        cls.partner_model = cls.env['ir.model']._get('res.partner')
        cls.rule = cls.env['elaf.cloud.rule'].with_user(cls.manager).create({
            'name': 'Partners', 'account_id': cls.account.id, 'model_id': cls.partner_model.id,
            'domain': "[('name', '=like', 'CloudT %')]"})
        cls.partner = cls.env['res.partner'].create({'name': 'CloudT Alpha'})
        cls.other_partner = cls.env['res.partner'].create({'name': 'Other Beta'})

    def setUp(self):
        super().setUp()
        self.drive = FakeGoogle()
        self.router = Router(self.drive)
        patcher = patch.object(cloud_http.CloudHttp, '_send', self.router)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sleeps = []
        sleeper = patch.object(cloud_http.time, 'sleep', lambda s: self.sleeps.append(s))
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.env['elaf.cloud.rule'].env.registry.clear_caches()

    # ------------------------------------------------------------------ helpers
    def attach(self, record=None, name='doc.txt', content=b'hello cloud', **vals):
        record = record or self.partner
        return self.env['ir.attachment'].create(dict({
            'name': name, 'res_model': record._name, 'res_id': record.id,
            'datas': base64.b64encode(content)}, **vals))

    def jobs(self, **domain):
        dom = [(k, '=', v) for k, v in domain.items()]
        return self.env['elaf.cloud.job'].sudo().search(dom, order='id')

    def run_queue(self):
        return self.env['elaf.cloud.job']._elaf_run_queue()

    def file_of(self, att):
        return self.env['elaf.cloud.file'].sudo().search([('attachment_id', '=', att.id)])

    def drive_files(self, name=None):
        return [f for f in self.drive.files.values() if f['mimeType'] != FakeGoogle.FOLDER and not f.get('trashed')
                and (name is None or f['name'] == name)]
