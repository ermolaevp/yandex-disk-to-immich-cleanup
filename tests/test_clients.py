import base64
import copy
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.parse
import urllib.request

from yandex_immich_cleanup.clients import (DownloadRedirect, HTTP, Immich, NoRedirect, Yandex,
                                          trusted_download)
from yandex_immich_cleanup.common import (AuthError, Failure, RemoteError, TransportError, checksum,
    folder, immich_url, load, locked, private_dir, save, scoped, stream_hash, validate_config)
from yandex_immich_cleanup.cli import execute, parser
from test_workflow import ASSET, CONFIG, OTHER, OWNER, ROOT, asset, item


class CommonTests(unittest.TestCase):
    def test_unicode_scope_and_folder_boundaries(self):
        self.assertEqual(folder('/Камера'), 'disk:/Камера')
        self.assertEqual(scoped('disk:/Камера/Фото.jpg', 'disk:/Камера'), 'disk:/Камера/Фото.jpg')
        for value in ('disk:/', 'disk:/Camera/', 'disk:/Camera/../Other', 'disk:/Camera//Other', 'trash:/Camera', 'disk:/Camera/./a'):
            with self.subTest(value=value), self.assertRaises(Failure):
                folder(value)
        for value in ('disk:/Camera2/a', 'disk:/Other/a', 'disk:/Camera'):
            with self.subTest(value=value), self.assertRaises(Failure):
                scoped(value, ROOT)

    def test_url_is_configurable_and_canonical(self):
        self.assertEqual(immich_url('https://photos.example.test/'), 'https://photos.example.test/api')
        self.assertEqual(immich_url('https://other.example.test/photos/api'), 'https://other.example.test/photos/api')
        for value in ('http://photos.example.test', 'https://key@photos.example.test', 'https://photos.example.test/?key=x'):
            with self.subTest(value=value), self.assertRaises(Failure):
                immich_url(value)

    def test_local_http_requires_explicit_boolean_opt_in(self):
        value = 'http://immich-server:2283'
        with self.assertRaises(Failure):
            validate_config({**CONFIG, 'immich_url': value})
        self.assertFalse(validate_config(copy.deepcopy(CONFIG))['allow_http_immich'])
        config = validate_config({**CONFIG, 'immich_url': value, 'allow_http_immich': True})
        self.assertEqual(config['immich_url'], value + '/api')
        for flag in ('false', 'true', 1, None):
            with self.subTest(flag=flag), self.assertRaises(Failure):
                validate_config({**CONFIG, 'allow_http_immich': flag})
        for bad in ('ftp://immich-server', 'http://key@immich-server', 'http://@immich-server',
                    'http://immich-server/?', 'http://immich-server/#', 'http://immich-server:0',
                    'http://immich-server:', 'http://immich-server:65536', 'http://immich-server/\napi'):
            with self.subTest(url=bad), self.assertRaises(Failure):
                immich_url(bad, allow_http=True)
        self.assertEqual(immich_url('http://[::1]:2283/prefix/api', allow_http=True),
                         'http://[::1]:2283/prefix/api')

    def test_private_modes_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            state = private_dir(Path(directory) / 'state')
            self.assertEqual(state.stat().st_mode & 0o777, 0o700)
            path = state / 'config.json'
            save(path, CONFIG)
            self.assertEqual(load(path), CONFIG)
            path.chmod(0o644)
            with self.assertRaises(Failure):
                load(path)
            alias = Path(directory) / 'alias'
            alias.symlink_to(state, target_is_directory=True)
            with self.assertRaises(Failure):
                private_dir(alias)
            with locked(state), self.assertRaises(Failure):
                with locked(state):
                    pass

    def test_checksum_normalization(self):
        value = asset()
        self.assertEqual(len(checksum(value)), 40)
        value['checksum'] = checksum(value)
        self.assertEqual(len(checksum(value)), 40)
        value['checksum'] = 'unsupported'
        with self.assertRaises(Failure):
            checksum(value)

    def test_streaming_and_size_bounds(self):
        value = b'x' * (2 * 1024 * 1024 + 17)
        response = Mock(wraps=io.BytesIO(value))
        self.assertEqual(stream_hash(response)['size'], len(value))
        self.assertTrue(all(call.args == (1024 * 1024,) for call in response.read.call_args_list))
        for expected in (len(value) - 1, len(value) + 1):
            with self.assertRaises(Failure):
                stream_hash(io.BytesIO(value), expected)

    def test_setup_hidden_keys_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            args = parser().parse_args(['--state-dir', str(Path(directory) / 'state'), 'setup',
                    '--immich-url', CONFIG['immich_url'], '--yandex-folder', ROOT, '--immich-album', 'Imported'])
            with patch('getpass.getpass', side_effect=['example-immich-secret', 'example-yandex-secret']), patch('sys.stdout', new_callable=io.StringIO) as stdout:
                execute(args)
            self.assertNotIn('secret', stdout.getvalue())
            value = load(args.state_dir / 'config.json')
            self.assertEqual(value['immich_url'], CONFIG['immich_url'])
            self.assertEqual((args.state_dir / 'config.json').stat().st_mode & 0o777, 0o600)

    def test_setup_local_http_and_transport_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state'
            args = parser().parse_args(['--state-dir', str(state), 'setup', '--allow-http-immich',
                '--immich-url', 'http://immich-server:2283', '--yandex-folder', ROOT, '--immich-album', 'Imported'])
            with patch('getpass.getpass', side_effect=['example-immich-secret', 'example-yandex-secret']), patch('sys.stdout', new_callable=io.StringIO):
                execute(args)
            self.assertTrue(load(state / 'config.json')['allow_http_immich'])
            for url, flag, direct in [('http://immich-server:2283/api', True, True),
                                       ('HTTP://immich-server:2283/api', True, True),
                                       (CONFIG['immich_url'], False, False),
                                       (CONFIG['immich_url'], True, False)]:
                save(state / 'config.json', {**CONFIG, 'immich_url': url, 'allow_http_immich': flag})
                yandex_http, immich_http = Mock(), Mock()
                with patch('yandex_immich_cleanup.cli.HTTP', side_effect=[yandex_http, immich_http]) as http, \
                     patch('yandex_immich_cleanup.cli.Workflow') as workflow, patch('sys.stdout', new_callable=io.StringIO):
                    workflow.return_value.inventory.return_value = {}
                    execute(parser().parse_args(['--state-dir', str(state), 'inventory']))
                    yandex, immich = workflow.call_args.args[2:4]
                    self.assertIs(yandex.http, yandex_http)
                    self.assertIs(immich.http, immich_http if direct else yandex_http)
                    self.assertEqual(http.call_count, 2 if direct else 1)
                    if direct:
                        self.assertEqual(http.call_args.kwargs, {'use_env_proxy': False})

    def test_status_uses_no_network(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(HTTP, 'open') as network:
            args = parser().parse_args(['--state-dir', str(Path(directory) / 'state'), 'status'])
            with patch('sys.stdout', new_callable=io.StringIO):
                execute(args)
            network.assert_not_called()


class HTTPTests(unittest.TestCase):
    def test_api_redirects_refused_and_download_credentials_confined(self):
        request = urllib.request.Request('https://downloader.disk.yandex.ru/x', headers={'Authorization': 'OAuth synthetic'})
        with self.assertRaises(Failure):
            NoRedirect().redirect_request(request, None, 302, '', {}, 'https://example.test')
        for url in ('http://downloader.disk.yandex.ru/x', 'https://yandex.ru.example.test/x',
                    'https://user@downloader.disk.yandex.ru/x', 'https://downloader.disk.yandex.ru:444/x'):
            with self.subTest(url=url), self.assertRaises(Failure):
                trusted_download(url)
        redirected = DownloadRedirect().redirect_request(request, None, 302, '', {}, 'https://storage.yandex.net/x')
        self.assertEqual(redirected.get_header('Authorization'), 'OAuth synthetic')
        with self.assertRaises(Failure):
            DownloadRedirect().redirect_request(request, None, 302, '', {}, 'https://example.test/x')

    def response(self, status=200, data=None):
        response = io.BytesIO(json.dumps(data).encode())
        response.status = status
        return response

    def error(self, code):
        return urllib.error.HTTPError('https://example.test?secret=hidden', code, 'remote secret', {}, io.BytesIO(b'secret body'))

    def test_401_retry_and_403_stop(self):
        h = HTTP(sleep=Mock())
        h.api = Mock()
        h.api.open.side_effect = [self.error(401), self.response(data={'ok': True})]
        self.assertEqual(h.json('Example', 'https://example.test')[1], {'ok': True})
        h.sleep.assert_called_once_with(10)
        h.api.open.side_effect = [self.error(403)]
        with self.assertRaises(AuthError) as error:
            h.json('Example', 'https://example.test')
        self.assertNotIn('secret', str(error.exception))
        self.assertEqual(h.api.open.call_count, 3)

    def test_delete_is_not_blindly_retried(self):
        h = HTTP(sleep=Mock())
        h.api = Mock()
        h.api.open.side_effect = self.error(503)
        with self.assertRaises(RemoteError):
            h.json('Example', 'https://example.test', 'DELETE', retry=False)
        self.assertEqual(h.api.open.call_count, 1)

    def test_interrupted_stream_retries_from_zero(self):
        h = HTTP(sleep=Mock())
        broken = Mock()
        broken.__enter__ = Mock(return_value=broken)
        broken.__exit__ = Mock(return_value=False)
        broken.read.side_effect = [b'partial', IncompleteRead(b'')]
        with patch.object(h, 'open', side_effect=[broken, io.BytesIO(b'complete')]), io.BytesIO() as output:
            result = h.hashes('Example', 'https://example.test', {}, output=output)
            self.assertEqual(result['size'], 8)
            self.assertEqual(output.getvalue(), b'complete')

    def test_readonly_transient_retry_bounded(self):
        h = HTTP(sleep=Mock())
        h.api = Mock()
        h.api.open.side_effect = self.error(429)
        with self.assertRaises(RemoteError):
            h.json('Example', 'https://example.test')
        self.assertEqual(h.api.open.call_count, 6)

    def test_upload_body_rewinds_for_retry(self):
        h = HTTP(sleep=Mock())
        h.api = Mock()
        sent = []
        def send(request, timeout):
            sent.append(request.data.read())
            if len(sent) == 1:
                raise self.error(503)
            return self.response(data={'id': ASSET})
        h.api.open.side_effect = send
        body = io.BytesIO(b'original multipart bytes')
        body.seek(0, 2)
        h.json('Immich', 'https://photos.example.test/api/assets', 'POST',
               {'x-immich-checksum': 'synthetic'}, body)
        self.assertEqual(sent, [b'original multipart bytes'] * 2)


class YandexTests(unittest.TestCase):
    def setUp(self):
        self.http = HTTP(sleep=Mock())
        self.y = Yandex('synthetic', ROOT, self.http)

    def test_no_media_endpoint_in_inventory_compare_or_apply(self):
        with self.assertRaises(Failure):
            self.y.request('GET', '/resources/download')
        for endpoint in ('/trash/resources', '/resources/upload'):
            with self.assertRaises(Failure):
                self.y.request('DELETE', endpoint)

    def test_paginated_recursive_unicode_inventory(self):
        nested = ROOT + '/Подпапка'
        files = [item('a.jpg'), item('b.jpg'), item('Подпапка/фото.jpg')]
        directory = {'path': nested, 'name': 'Подпапка', 'type': 'dir', 'modified': 'stable', 'resource_id': 'nested'}
        def request(method, endpoint='/resources', params=None):
            self.assertEqual(method, 'GET')
            path = params['path']
            parent = {'path': path, 'type': 'dir', 'modified': 'stable', 'resource_id': 'nested' if path == nested else 'root'}
            if 'offset' not in params:
                return 200, parent
            offset = params['offset']
            values = [files[0], directory, files[1]] if path == ROOT else [files[2]]
            return 200, {**parent, '_embedded': {'offset': offset, 'total': len(values), 'items': values[offset:offset + 2]}}
        self.y.request = Mock(side_effect=request)
        self.assertEqual(len(self.y.inventory()), 3)
        self.assertTrue(any(c.kwargs.get('params', {}).get('offset') == 2 for c in self.y.request.call_args_list))

    def test_incomplete_pagination_fails_closed(self):
        page = {'path': ROOT, 'type': 'dir', '_embedded': {'offset': 0, 'total': 1, 'items': []}}
        self.y.request = Mock(return_value=(200, page))
        with self.assertRaises(Failure):
            self.y.inventory()

    def test_delete_guard_and_folder_rejected(self):
        self.y.request = Mock(return_value=(204, None))
        self.y.delete(item(), True)
        params = self.y.request.call_args.kwargs['params']
        self.assertEqual(params['permanently'], 'true')
        self.assertEqual(params['md5'], item()['md5'])
        directory = item(type='dir')
        with self.assertRaises(Failure):
            self.y.delete(directory, True)

    def test_async_operation_host_confined(self):
        for url in ('https://example.test/v1/disk/operations/x', 'https://cloud-api.yandex.net/v1/disk/resources'):
            with self.assertRaises(Failure):
                self.y.wait(url)

    def test_download_metadata_checked_before_and_after(self):
        value = item()
        self.y.allow_downloads = True
        self.y.metadata = Mock(side_effect=[value, {**value, 'resource_id': 'changed'}])
        self.y.request = Mock(return_value=(200, {'href': 'https://downloader.disk.yandex.ru/x',
                                                  'method': 'GET', 'templated': False}))
        self.http.hashes = Mock(return_value=stream_hash(io.BytesIO(b'original image')))
        with self.assertRaises(Failure), io.BytesIO() as output:
            self.y.download(value, output)
        self.assertEqual(self.y.metadata.call_count, 2)
        self.y.metadata = Mock(return_value=None)
        self.y.request.reset_mock()
        with self.assertRaises(Failure), io.BytesIO() as output:
            self.y.download(value, output)
        self.y.request.assert_not_called()


class ImmichTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.i = Immich(CONFIG['immich_url'], 'synthetic', self.http)
        self.i.owner = OWNER

    def test_server_url_and_key_header(self):
        self.http.json.return_value = (200, {'id': OWNER})
        self.assertEqual(self.i.authenticate(), OWNER)
        call = self.http.json.call_args
        self.assertEqual(call.args[1], CONFIG['immich_url'] + '/users/me')
        self.assertEqual(call.args[3]['x-api-key'], 'synthetic')

    def test_catalog_pagination_and_account_restriction(self):
        foreign = asset(id='00000000-0000-4000-8000-000000000006', owner=OTHER)
        pages = [
            {'items': [asset()], 'nextPage': '2'}, {'items': [foreign], 'nextPage': None},
            {'items': [], 'nextPage': None}, {'items': [], 'nextPage': None}, {'items': [], 'nextPage': None}]
        self.http.json.side_effect = [(200, {'assets': p}) for p in pages]
        catalog = self.i.catalog()
        self.assertEqual([a['id'] for a in catalog], [ASSET])
        bodies = [json.loads(c.args[4]) for c in self.http.json.call_args_list]
        self.assertEqual({b['visibility'] for b in bodies}, {'timeline', 'archive', 'hidden', 'locked'})
        self.assertTrue(all(b['withStacked'] for b in bodies))

    def test_original_not_preview_or_edited(self):
        a = asset()
        self.http.hashes.return_value = stream_hash(io.BytesIO(b'original image'))
        with patch.object(self.i, 'asset', return_value=a):
            self.i.hashes(a)
        self.assertTrue(self.http.hashes.call_args.args[1].endswith('/original?edited=false'))

    def test_original_change_and_checksum_mismatch(self):
        a = asset()
        self.http.hashes.return_value = stream_hash(io.BytesIO(b'original image'))
        changed = {**a, 'updatedAt': 'changed'}
        with patch.object(self.i, 'asset', return_value=changed), self.assertRaises(Failure):
            self.i.hashes(a)
        self.http.hashes.return_value = stream_hash(io.BytesIO(b'wrong image'))
        with self.assertRaises(Failure):
            self.i.hashes(a)

    def test_duplicate_owned_album_names_stop(self):
        album = {'id': '00000000-0000-4000-8000-000000000004', 'albumName': 'Imported',
                 'albumUsers': [{'user': {'id': OWNER}}]}
        self.http.json.return_value = (200, [album, album])
        with self.assertRaises(Failure):
            self.i.album('Imported')

    def test_no_immich_delete_endpoint(self):
        with self.assertRaises(Failure):
            self.i.call('DELETE', '/assets')
        self.http.json.assert_not_called()

    def test_multipart_exact_bytes_unicode_filename_and_checksum(self):
        data = b'unchanged original bytes'
        value = item('снимок.JPG', data)
        captured = {}
        def send(service, url, method, headers, body, retry):
            captured.update(headers=headers, body=body.read())
            return 201, {'id': ASSET, 'status': 'created'}
        self.http.json.side_effect = send
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.i.upload(value, io.BytesIO(data), stream_hash(io.BytesIO(data)), directory), ASSET)
        self.assertIn(data, captured['body'])
        self.assertIn(value['name'].encode(), captured['body'])
        self.assertEqual(int(captured['headers']['Content-Length']), len(captured['body']))
        self.assertEqual(captured['headers']['x-immich-checksum'], stream_hash(io.BytesIO(data))['sha1'])


if __name__ == '__main__':
    unittest.main()
