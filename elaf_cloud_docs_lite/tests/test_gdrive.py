import hashlib
import io
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged

from odoo.addons.elaf_cloud_docs_lite.models.adapters import base, gdrive
from odoo.addons.elaf_cloud_docs_lite.models.cloud_http import CloudError

from .common import CloudCommon, FakeResponse


@tagged('post_install', '-at_install')
class TestGoogleDriveAdapter(CloudCommon):

    def adapter(self):
        return self.account._elaf_adapter()

    def opener(self, data):
        return lambda: io.BytesIO(data)

    def test_token_refresh_and_storage(self):
        adapter = self.adapter()
        self.assertEqual(adapter.test(), 'drive.owner@example.com')
        refresh = [c for c in self.drive.token_calls if c['grant_type'] == 'refresh_token']
        self.assertEqual(len(refresh), 1)
        self.assertEqual(refresh[0]['refresh_token'], '1//REFRESH-TOKEN-SECRET')
        self.assertEqual(refresh[0]['client_secret'], 'GOCSPX-CLIENT-SECRET-VALUE')
        # The access token is stored with its expiry and reused (no second refresh).
        adapter.quota()
        self.assertEqual(len(self.drive.token_calls), 1)
        # An expired token is refreshed on the next call.
        secret = self.env['elaf.cloud.secret'].sudo().search([('account_id', '=', self.account.id), ('key', '=', 'access_token')])
        secret.expires_at = fields.Datetime.now()
        self.adapter().test()
        self.assertEqual(len(self.drive.token_calls), 2)

    def test_refresh_on_401(self):
        adapter = self.adapter()
        adapter.test()
        self.drive.tokens['access'] = 'ya29.ROTATED'          # the server revoked the cached token
        self.drive.token_calls.clear()
        self.assertEqual(adapter.test(), 'drive.owner@example.com')
        self.assertEqual(len(self.drive.token_calls), 1, "one refresh after the 401, then the call succeeds")

    def test_refresh_failure_is_an_auth_error(self):
        self.drive.refresh_ok = False
        with self.assertRaises(CloudError) as ctx:
            self.adapter().test()
        self.assertEqual(ctx.exception.kind, 'auth')
        self.assertNotIn('REFRESH-TOKEN-SECRET', str(ctx.exception))

    def test_ensure_folder_creates_then_reuses(self):
        adapter = self.adapter()
        meta = adapter.ensure_folder(['Odoo', 'Contacts', "O'Brien (7)"])
        self.assertEqual(meta['name'], "O'Brien (7)")
        self.assertTrue(meta['is_folder'])
        n = len(self.drive.files)
        again = adapter.ensure_folder(['Odoo', 'Contacts', "O'Brien (7)"])
        self.assertEqual(again['id'], meta['id'])
        self.assertEqual(len(self.drive.files), n, "existing folders are found, not duplicated")
        self.assertEqual(adapter.web_url(meta), 'https://drive.google.com/drive/folders/%s' % meta['id'])

    def test_upload_small_multipart(self):
        adapter = self.adapter()
        folder = adapter.ensure_folder(['Odoo'])
        data = b'small file'
        meta = adapter.upload(folder['id'], 'a.txt', self.opener(data), len(data), 'text/plain')
        self.assertEqual(meta['size'], len(data))
        self.assertEqual(meta['checksum'], 'md5:%s' % hashlib.md5(data).hexdigest())
        self.assertEqual(adapter.local_checksum(self.opener(data), len(data)), meta['checksum'])
        upload = [c for c in self.router.calls if '/upload/' in c['url']][-1]
        self.assertEqual(upload['params']['uploadType'], 'multipart')
        self.assertEqual(upload['params']['supportsAllDrives'], 'true')
        # New content for the same file id.
        meta2 = adapter.upload(folder['id'], 'a.txt', self.opener(b'v2'), 2, 'text/plain', file_id=meta['id'])
        self.assertEqual(meta2['id'], meta['id'])
        self.assertEqual(b''.join(adapter.download(meta['id'])), b'v2')

    def test_upload_chunked_resumable(self):
        adapter = self.adapter()
        folder = adapter.ensure_folder(['Odoo'])
        data = bytes(range(256)) * 4096        # 1 MiB
        with patch.object(gdrive, 'CHUNK', 256 * 1024), patch.object(adapter, 'chunk_size', 256 * 1024):
            meta = adapter.upload(folder['id'], 'big.bin', self.opener(data), len(data), 'application/octet-stream')
        puts = [c for c in self.router.calls if c['method'] == 'PUT']
        self.assertEqual(len(puts), 4, "four 256 KiB chunks")
        self.assertEqual(puts[0]['headers']['Content-Range'], 'bytes 0-262143/1048576')
        self.assertEqual(puts[-1]['headers']['Content-Range'], 'bytes 786432-1048575/1048576')
        self.assertEqual(meta['size'], len(data))
        self.assertEqual(self.drive.files[meta['id']]['content'], data)

    def test_chunks_are_read_in_blocks(self):
        reads = []

        class Spy(io.BytesIO):
            def read(self, size=-1):
                reads.append(size)
                return super().read(size)
        list(base.iter_chunks(lambda: Spy(b'x' * 100), 30))
        self.assertTrue(all(size == 30 for size in reads), "never read the whole file at once")

    def test_rename_move_trash_and_stat(self):
        adapter = self.adapter()
        a = adapter.ensure_folder(['A'])
        b = adapter.ensure_folder(['B'])
        meta = adapter.upload(a['id'], 'x.txt', self.opener(b'x'), 1, 'text/plain')
        self.assertEqual(adapter.rename(meta['id'], 'y.txt')['name'], 'y.txt')
        moved = adapter.move(meta['id'], b['id'])
        self.assertEqual(moved['parent_id'], b['id'])
        patch_call = [c for c in self.router.calls if c['method'] == 'PATCH'][-1]
        self.assertEqual(patch_call['params']['removeParents'], a['id'])
        self.assertTrue(adapter.find(b['id'], 'y.txt'))
        adapter.delete(meta['id'])
        self.assertTrue(self.drive.files[meta['id']]['trashed'], "delete moves to the trash")
        self.assertIsNone(adapter.stat(meta['id']), "a trashed file is gone for the engine")
        self.assertIsNone(adapter.stat('missing'))
        adapter.delete('missing')     # deleting a missing file is not an error

    def test_list_folder_and_changes(self):
        adapter = self.adapter()
        changes, cursor = adapter.list_changes(None)
        self.assertEqual(changes, {'parents': set(), 'files': set()})
        folder = adapter.ensure_folder(['Odoo'])
        meta = adapter.upload(folder['id'], 'c.txt', self.opener(b'c'), 1, 'text/plain')
        changes, cursor2 = adapter.list_changes(cursor)
        self.assertIn(folder['id'], changes['parents'])
        self.assertIn(meta['id'], changes['files'])
        self.assertNotEqual(cursor, cursor2)
        self.assertEqual([m['name'] for m in adapter.list_folder(folder['id'])], ['c.txt'])

    def test_quota_and_errors(self):
        adapter = self.adapter()
        self.assertEqual(adapter.quota(), {'used': 1048576, 'total': 16106127360})
        self.router.queue = [FakeResponse(429, {'error': {'message': 'Rate'}}, {'Retry-After': '3'})] * 5
        with self.assertRaises(CloudError) as ctx:
            adapter.quota()
        self.assertEqual(ctx.exception.kind, 'rate_limited')
        self.assertEqual(self.sleeps, [3.0] * 4)

    def test_authorize_url_pkce(self):
        verifier, challenge = base.new_pkce()
        self.assertTrue(43 <= len(verifier) <= 128)
        url = self.adapter().authorize_url('cid', 'https://odoo.example.com/elaf_cloud/oauth/callback', 'STATE', challenge)
        self.assertIn('code_challenge=%s' % challenge, url)
        self.assertIn('code_challenge_method=S256', url)
        self.assertIn('access_type=offline', url)
        self.assertIn('state=STATE', url)
        self.assertTrue(url.startswith('https://accounts.google.com/o/oauth2/v2/auth?'))
