"""Google Drive (My Drive and shared drives) through the Drive v3 REST API."""
import json
import uuid

from ..cloud_http import CloudError
from .base import CHUNK, CloudAdapter, read_all

API = 'https://www.googleapis.com/drive/v3'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3/files'
FOLDER_MIME = 'application/vnd.google-apps.folder'
# Native Google files (Docs, Sheets, shortcuts...) have no content to download: never synced.
NATIVE_PREFIX = 'application/vnd.google-apps.'
SEARCH_CAP = 5000
FIELDS = 'id,name,size,md5Checksum,version,modifiedTime,webViewLink,parents,mimeType,trashed'
# Resumable chunks must be multiples of 256 KiB.
RESUMABLE_CHUNK = 32 * 256 * 1024


def _q(value):
    """Quote a value for a Drive query string."""
    return "'%s'" % str(value).replace('\\', '\\\\').replace("'", "\\'")


class GoogleDriveAdapter(CloudAdapter):
    code = 'gdrive'
    label = 'Google Drive'
    auth_url = 'https://accounts.google.com/o/oauth2/v2/auth'
    token_url = 'https://oauth2.googleapis.com/token'
    scope = 'https://www.googleapis.com/auth/drive'
    supports_delta = True
    checksum_algorithm = 'md5'
    chunk_size = RESUMABLE_CHUNK

    def _authorize_extra(self):
        # offline + consent: Google returns a refresh token.
        return {'scope': self.scope, 'access_type': 'offline', 'prompt': 'consent',
                'include_granted_scopes': 'true'}

    # ------------------------------------------------------------------ helpers
    def _drive_params(self, listing=False):
        params = {'supportsAllDrives': 'true'}
        if listing:
            params['includeItemsFromAllDrives'] = 'true'
            if self.config.get('drive_id'):
                params['corpora'] = 'drive'
                params['driveId'] = self.config['drive_id']
        return params

    def _meta(self, item):
        if not item:
            return None
        is_folder = item.get('mimeType') == FOLDER_MIME
        md5 = item.get('md5Checksum')
        return {
            'id': item.get('id'),
            'name': item.get('name'),
            'parent_id': (item.get('parents') or [None])[0],
            'size': int(item.get('size') or 0),
            'checksum': ('md5:%s' % md5) if md5 else None,
            'revision': md5 or str(item.get('version') or ''),
            'modified': item.get('modifiedTime'),
            'web_url': item.get('webViewLink') or self.web_url(item.get('id'), is_folder),
            'is_folder': is_folder,
            'deleted': bool(item.get('trashed')),
        }

    def _search(self, query, page_size=100, cap=SEARCH_CAP):
        params = dict(self._drive_params(listing=True), q=query, pageSize=page_size,
                      fields='nextPageToken,files(%s)' % FIELDS, spaces='drive')
        items = []
        while True:
            body = self.call_json('GET', API + '/files', params=params)
            items.extend(body.get('files') or [])
            token = body.get('nextPageToken')
            if not token or (cap and len(items) >= cap):
                return items
            params['pageToken'] = token

    # ------------------------------------------------------------------ interface
    def test(self):
        body = self.call_json('GET', API + '/about', params={'fields': 'user(emailAddress,displayName)'})
        user = body.get('user') or {}
        return user.get('emailAddress') or user.get('displayName') or self.label

    def root_id(self):
        return self.config.get('root_id') or self.config.get('drive_id') or 'root'

    def ensure_folder(self, parts, parent_id=None):
        parent = parent_id or self.root_id()
        meta = None
        for name in parts:
            query = "name = %s and %s in parents and mimeType = '%s' and trashed = false" % (
                _q(name), _q(parent), FOLDER_MIME)
            found = self._search(query, page_size=10)
            if found:
                item = sorted(found, key=lambda f: f.get('id'))[0]
            else:
                # Not idempotent: never re-sent blindly (the next run finds the folder by name).
                item = self.call_json('POST', API + '/files', params=dict(self._drive_params(), fields=FIELDS),
                                      json={'name': name, 'mimeType': FOLDER_MIME, 'parents': [parent]},
                                      retry=False)
            meta = self._meta(item)
            parent = meta['id']
        return meta or self.stat(parent)

    def find(self, folder_id, name):
        query = "name = %s and %s in parents and mimeType != '%s' and trashed = false" % (
            _q(name), _q(folder_id), FOLDER_MIME)
        found = [f for f in self._search(query, page_size=10)
                 if not (f.get('mimeType') or '').startswith(NATIVE_PREFIX)]
        if not found:
            return None
        return self._meta(sorted(found, key=lambda f: f.get('id'))[0])

    def list_folder(self, folder_id):
        """Every downloadable file of the folder (no cap: deletion detection needs the full list)."""
        query = "%s in parents and mimeType != '%s' and trashed = false" % (_q(folder_id), FOLDER_MIME)
        return [self._meta(item) for item in self._search(query, cap=None)
                if not (item.get('mimeType') or '').startswith(NATIVE_PREFIX)]

    def upload(self, folder_id, name, opener, size, mimetype, file_id=None):
        mimetype = mimetype or 'application/octet-stream'
        if size > CHUNK:
            return self._upload_resumable(folder_id, name, opener, size, mimetype, file_id)
        data = read_all(opener)
        metadata = {'name': name} if file_id else {'name': name, 'parents': [folder_id]}
        boundary = 'elaf-%s' % uuid.uuid4().hex
        body = b''.join([
            ('--%s\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n' % boundary).encode('ascii'),
            json.dumps(metadata).encode('utf-8'),
            ('\r\n--%s\r\nContent-Type: %s\r\n\r\n' % (boundary, mimetype)).encode('ascii'),
            data,
            ('\r\n--%s--' % boundary).encode('ascii'),
        ])
        params = dict(self._drive_params(), uploadType='multipart', fields=FIELDS)
        headers = {'Content-Type': 'multipart/related; boundary=%s' % boundary}
        if file_id:
            item = self.call_json('PATCH', '%s/%s' % (UPLOAD, file_id), params=params, data=body, headers=headers)
        else:
            # Not idempotent: never re-sent blindly (the retried job finds the file by name first).
            item = self.call_json('POST', UPLOAD, params=params, data=body, headers=headers, retry=False)
        return self._meta(item)

    def _upload_resumable(self, folder_id, name, opener, size, mimetype, file_id):
        metadata = {'name': name} if file_id else {'name': name, 'parents': [folder_id]}
        params = dict(self._drive_params(), uploadType='resumable', fields=FIELDS)
        headers = {'X-Upload-Content-Type': mimetype, 'X-Upload-Content-Length': str(size),
                   'Content-Type': 'application/json; charset=UTF-8'}
        url = '%s/%s' % (UPLOAD, file_id) if file_id else UPLOAD
        start = self.call('PATCH' if file_id else 'POST', url, params=params, json=metadata, headers=headers)
        session = start.headers.get('Location')
        if not session or not session.startswith('https://www.googleapis.com/'):
            raise CloudError('server', '%s: no resumable session was opened' % self.label)
        # Offset-driven: after every fragment the server says (308 Range) how many bytes it kept.
        # A fragment that failed may have been stored anyway: ask the session, resume from there.
        item = None
        offset = 0
        recoveries = 0
        handle = opener()
        try:
            while item is None:
                handle.seek(offset)
                block = handle.read(self.chunk_size)
                if not block:
                    break
                last = offset + len(block) - 1
                queried = False
                try:
                    response = self.call('PUT', session, data=block, ok_status=(308,), headers={
                        'Content-Length': str(len(block)), 'Content-Range': 'bytes %d-%d/%d' % (offset, last, size)})
                except CloudError as exc:
                    recoveries += 1
                    if not exc.transient or recoveries > 3:
                        raise
                    queried = True
                    response = self.call('PUT', session, data=b'', ok_status=(308,), headers={
                        'Content-Length': '0', 'Content-Range': 'bytes */%d' % size})
                if response.status_code in (200, 201):
                    item = response.json()
                    break
                held = response.headers.get('Range') or ''
                try:
                    next_offset = int(held.rsplit('-', 1)[1]) + 1 if held else 0
                except (IndexError, ValueError):
                    raise CloudError('server', '%s: unreadable upload range (%s)' % (self.label, held[:40]))
                if next_offset <= offset and not queried:
                    # The server kept nothing of an accepted fragment: do not loop for ever.
                    recoveries += 1
                    if recoveries > 3:
                        raise CloudError('server', '%s: the upload does not progress' % self.label)
                offset = next_offset
        finally:
            handle.close()
        if item is None:
            raise CloudError('server', '%s: the upload did not complete' % self.label)
        return self._meta(item)

    def stat(self, file_id):
        try:
            item = self.call_json('GET', '%s/files/%s' % (API, file_id), params=dict(self._drive_params(), fields=FIELDS))
        except CloudError as exc:
            if exc.kind == 'not_found':
                return None
            raise
        meta = self._meta(item)
        return None if meta['deleted'] else meta

    def download(self, file_id):
        response = self.call('GET', '%s/files/%s' % (API, file_id), params=dict(self._drive_params(), alt='media'),
                             stream=True)
        return response.iter_content(1024 * 1024)

    def move(self, item_id, parent_id, name=None):
        current = self.stat(item_id)
        if not current:
            raise CloudError('not_found', '%s: the item no longer exists' % self.label)
        params = dict(self._drive_params(), addParents=parent_id, fields=FIELDS)
        if current.get('parent_id'):
            params['removeParents'] = current['parent_id']
        body = {'name': name} if name else {}
        return self._meta(self.call_json('PATCH', '%s/files/%s' % (API, item_id), params=params, json=body))

    def rename(self, item_id, name):
        params = dict(self._drive_params(), fields=FIELDS)
        return self._meta(self.call_json('PATCH', '%s/files/%s' % (API, item_id), params=params, json={'name': name}))

    def delete(self, item_id, trash=True):
        try:
            if trash:
                self.call('PATCH', '%s/files/%s' % (API, item_id), params=self._drive_params(), json={'trashed': True})
            else:
                self.call('DELETE', '%s/files/%s' % (API, item_id), params=self._drive_params())
        except CloudError as exc:
            if exc.kind != 'not_found':
                raise

    def list_changes(self, cursor):
        params = self._drive_params(listing=True)
        params.pop('corpora', None)
        if not cursor:
            body = self.call_json('GET', API + '/changes/startPageToken', params=params)
            return {'parents': set(), 'files': set()}, body.get('startPageToken')
        params.update(pageToken=cursor, pageSize=500, includeRemoved='true',
                      fields='nextPageToken,newStartPageToken,changes(fileId,removed,file(id,parents,trashed))')
        parents, files = set(), set()
        while True:
            body = self.call_json('GET', API + '/changes', params=params)
            for change in body.get('changes') or []:
                files.add(change.get('fileId'))
                for parent in (change.get('file') or {}).get('parents') or []:
                    parents.add(parent)
            if body.get('newStartPageToken'):
                return {'parents': parents, 'files': files}, body['newStartPageToken']
            if not body.get('nextPageToken'):
                return {'parents': parents, 'files': files}, cursor
            params['pageToken'] = body['nextPageToken']

    def web_url(self, meta_or_id, is_folder=False):
        if isinstance(meta_or_id, dict):
            if meta_or_id.get('web_url'):
                return meta_or_id['web_url']
            is_folder = meta_or_id.get('is_folder')
            meta_or_id = meta_or_id.get('id')
        if not meta_or_id:
            return False
        if is_folder:
            return 'https://drive.google.com/drive/folders/%s' % meta_or_id
        return 'https://drive.google.com/file/d/%s/view' % meta_or_id

    def quota(self):
        body = self.call_json('GET', API + '/about', params={'fields': 'storageQuota'})
        quota = body.get('storageQuota') or {}
        if 'usage' not in quota:
            return None
        total = quota.get('limit')
        return {'used': int(quota.get('usage') or 0), 'total': int(total) if total else None}
