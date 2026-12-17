"""Provider adapter interface (spec §2). One subclass per provider, plain ``requests`` only.

Every method works on *references* that the provider understands (Drive/Graph ids, Dropbox
``id:...`` ids, S3 keys and prefixes). Metadata is returned as a plain dict::

    {'id', 'name', 'parent_id', 'size', 'checksum', 'revision', 'modified', 'web_url',
     'is_folder', 'deleted'}

``checksum`` is ``'<algorithm>:<hex>'`` (or None when the provider gives none); ``revision``
changes when the *content* changes (used for conflict detection).

Files are read through an ``opener`` (a callable returning a new binary file object), in
chunks: a large file is never loaded in memory (spec §4).
"""
import base64
import hashlib
import os
import secrets
from urllib.parse import urlencode

from ..cloud_http import CloudError

MB = 1024 * 1024
CHUNK = 8 * MB          # above this size uploads are chunked/resumable (spec §2)
READ_BLOCK = 1 * MB


def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def new_pkce():
    """(verifier, S256 challenge) as in RFC 7636."""
    verifier = b64url(os.urandom(48))
    challenge = b64url(hashlib.sha256(verifier.encode('ascii')).digest())
    return verifier, challenge


def new_state():
    return secrets.token_urlsafe(32)


def iter_chunks(opener, size=CHUNK):
    """Yield (offset, bytes) blocks of at most ``size`` bytes from a new file object."""
    handle = opener()
    try:
        offset = 0
        while True:
            block = handle.read(size)
            if not block:
                break
            yield offset, block
            offset += len(block)
    finally:
        handle.close()


def file_hash(opener, algorithm):
    digest = hashlib.new(algorithm)
    for _offset, block in iter_chunks(opener, READ_BLOCK):
        digest.update(block)
    return digest.hexdigest()


def read_all(opener, limit=CHUNK):
    """Read a small file completely (callers only use it below the chunk size)."""
    handle = opener()
    try:
        data = handle.read(limit + 1)
    finally:
        handle.close()
    if len(data) > limit:
        raise ValueError('file larger than the in-memory limit')
    return data


class CloudAdapter(object):
    """Base class. Subclasses set the class attributes and implement the methods."""

    code = None
    label = ''
    oauth = True
    auth_url = None
    token_url = None
    scope = ''
    supports_delta = False
    supports_trash = True
    checksum_algorithm = None      # md5, sha1, dropbox, s3etag
    chunk_size = CHUNK

    def __init__(self, config, http, credentials):
        """``config``: dict of non-secret settings; ``credentials``: object with
        ``access_token(force=False)``, ``client_secret()`` and ``secret_key()``."""
        self.config = config or {}
        self.http = http
        self.credentials = credentials

    # ------------------------------------------------------------------ OAuth
    def authorize_url(self, client_id, redirect_uri, state, challenge):
        params = {
            'client_id': client_id, 'redirect_uri': redirect_uri, 'response_type': 'code',
            'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256',
        }
        params.update(self._authorize_extra())
        return '%s?%s' % (self._auth_endpoint(), urlencode(params))

    def _auth_endpoint(self):
        return self.auth_url

    def _token_endpoint(self):
        return self.token_url

    def _authorize_extra(self):
        return {'scope': self.scope} if self.scope else {}

    def exchange_code(self, code, redirect_uri, verifier, client_id, client_secret):
        data = {
            'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri,
            'client_id': client_id, 'client_secret': client_secret, 'code_verifier': verifier,
        }
        return self._token_call(data)

    def refresh(self, refresh_token, client_id, client_secret):
        data = {'grant_type': 'refresh_token', 'refresh_token': refresh_token,
                'client_id': client_id, 'client_secret': client_secret}
        return self._token_call(data)

    def _token_call(self, data):
        try:
            body = self.http.json('POST', self._token_endpoint(), data=data,
                                  headers={'Accept': 'application/json'})
        except CloudError as exc:
            if exc.status in (400, 401):
                # invalid_grant / invalid_client: the stored authorisation is no longer valid.
                raise CloudError('auth', exc.message, status=exc.status, code=exc.code)
            raise
        if not body.get('access_token'):
            raise CloudError('auth', '%s: no access token in the answer' % self.label)
        return {
            'access_token': body['access_token'],
            'refresh_token': body.get('refresh_token'),
            'expires_in': int(body.get('expires_in') or 3600),
        }

    # ------------------------------------------------------------------ helpers
    def _auth(self, force=False):
        return {'Authorization': 'Bearer %s' % self.credentials.access_token(force=force)}

    def _reauth(self):
        return self._auth(force=True)

    def call(self, method, url, **kwargs):
        headers = dict(self._auth(), **(kwargs.pop('headers', None) or {}))
        return self.http.request(method, url, headers=headers, on_unauthorized=self._reauth, **kwargs)

    def call_json(self, method, url, **kwargs):
        response = self.call(method, url, **kwargs)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise CloudError('server', '%s: unreadable answer (HTTP %s)' % (self.label, response.status_code))

    def local_checksum(self, opener, size):
        """The checksum of a local file in this provider's algorithm (or None)."""
        if self.checksum_algorithm in ('md5', 'sha1', 'sha256'):
            return '%s:%s' % (self.checksum_algorithm, file_hash(opener, self.checksum_algorithm))
        return None

    # ------------------------------------------------------------------ interface
    def test(self):
        """Check the connection; return a short description (account e-mail, drive name)."""
        raise NotImplementedError

    def root_id(self):
        raise NotImplementedError

    def ensure_folder(self, parts, parent_id=None):
        """Create (or find) the folder path ``parts`` under ``parent_id`` (default: the account
        root); return the metadata of the last folder."""
        raise NotImplementedError

    def find(self, folder_id, name):
        """Metadata of the file ``name`` directly in ``folder_id`` (or None)."""
        raise NotImplementedError

    def list_folder(self, folder_id):
        """Metadata of the files (not sub-folders) directly in ``folder_id``."""
        raise NotImplementedError

    def upload(self, folder_id, name, opener, size, mimetype, file_id=None):
        """Upload a new file (``file_id`` None) or new content for ``file_id``. Chunked above
        :data:`CHUNK`. Returns the metadata of the stored file."""
        raise NotImplementedError

    def stat(self, file_id):
        """Metadata of a file or folder, or None when it does not exist (or is in the trash)."""
        raise NotImplementedError

    def download(self, file_id):
        """An iterator of byte blocks of the file content."""
        raise NotImplementedError

    def move(self, item_id, parent_id, name=None):
        raise NotImplementedError

    def rename(self, item_id, name):
        raise NotImplementedError

    def delete(self, item_id, trash=True):
        raise NotImplementedError

    def list_changes(self, cursor):
        """(changes, new_cursor). ``changes`` = {'parents': set of folder ids, 'files': set of
        file ids} touched since ``cursor``; with no cursor, the current cursor and no change."""
        return {'parents': set(), 'files': set()}, cursor

    def web_url(self, meta_or_id, is_folder=False):
        raise NotImplementedError

    def quota(self):
        """{'used': bytes, 'total': bytes or None} or None when the provider gives none."""
        return None
