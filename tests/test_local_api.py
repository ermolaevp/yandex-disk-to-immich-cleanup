"""Real loopback HTTP, synthetic accounts/media, and in-memory Yandex metadata."""
import copy
from email import policy
from email.parser import BytesParser
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.request
from urllib.parse import parse_qs, urlsplit

from yandex_immich_cleanup.cli import execute, parser
from yandex_immich_cleanup.clients import HTTP, Immich
from yandex_immich_cleanup.common import Failure, load, locked, private_dir, save, stream_hash
from test_workflow import CONFIG, FakeYandex, asset, item


class LocalAPI:
    def __init__(self):
        self.owners = {}
        self.assets = {}
        self.data = {}
        self.albums = {}
        self.members = {}
        self.events = []
        self.requests = []

    def add_owner(self, index):
        owner = f'00000000-0000-4000-8000-{index:012d}'
        token = f'synthetic-immich-{index}'
        self.owners[token] = owner
        album_id = f'00000000-0000-4000-8000-{100 + index:012d}'
        self.albums[album_id] = {'id': album_id, 'albumName': 'Imported',
                                'albumUsers': [{'user': {'id': owner}}]}
        self.members[album_id] = set()
        self.add_asset(owner, b'existing original', index)
        return owner, token

    def add_asset(self, owner, data, index=None):
        for id, value in self.assets.items():
            if value['ownerId'] == owner and self.data[id] == data:
                return id
        index = index if index is not None else 1000 + len(self.assets)
        id = f'00000000-0000-4000-8000-{10000 + index:012d}'
        self.assets[id] = asset(data, id=id, owner=owner)
        self.data[id] = data
        return id

    def handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, code, payload, binary=False):
                body = payload if binary else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/octet-stream' if binary else 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_request(self):
                parsed = urlsplit(self.path)
                token = self.headers.get('x-api-key')
                owner = api.owners.get(token)
                api.requests.append((self.command, self.path, token))
                if not owner:
                    return self.respond(403, {})
                length = int(self.headers.get('Content-Length', '0'))
                raw = self.rfile.read(length) if length else b''
                body = json.loads(raw) if raw and self.headers.get('Content-Type', '').startswith('application/json') else None
                if parsed.path == '/api/redirect':
                    self.send_response(302)
                    self.send_header('Location', api.redirect_url)
                    self.end_headers()
                    return
                if self.command == 'GET' and parsed.path == '/api/users/me':
                    return self.respond(200, {'id': owner})
                if self.command == 'POST' and parsed.path == '/api/search/metadata':
                    # Include partners' assets deliberately: the client must filter them.
                    values = list(api.assets.values()) if body['visibility'] == 'timeline' else []
                    return self.respond(200, {'assets': {'items': values, 'nextPage': None}})
                if parsed.path.startswith('/api/assets/') and self.command == 'GET':
                    id = parsed.path.split('/')[3]
                    value = api.assets.get(id)
                    if not value or value['ownerId'] != owner:
                        return self.respond(404, {})
                    if parsed.path.endswith('/original'):
                        if parse_qs(parsed.query).get('edited') != ['false']:
                            return self.respond(400, {})
                        api.events.append(('hash', owner, id))
                        return self.respond(200, api.data[id], binary=True)
                    return self.respond(200, value)
                if self.command == 'GET' and parsed.path == '/api/albums':
                    query = parse_qs(parsed.query)
                    values = [a for a in api.albums.values() if a['albumUsers'][0]['user']['id'] == owner]
                    if 'assetId' in query:
                        values = [a for a in values if query['assetId'][0] in api.members[a['id']]]
                    return self.respond(200, values)
                if self.command == 'PUT' and parsed.path.startswith('/api/albums/') and parsed.path.endswith('/assets'):
                    id = parsed.path.split('/')[3]
                    if id not in api.albums or api.albums[id]['albumUsers'][0]['user']['id'] != owner:
                        return self.respond(403, {})
                    if any(api.assets.get(value, {}).get('ownerId') != owner for value in body['ids']):
                        return self.respond(403, {})
                    api.members[id].update(body['ids'])
                    return self.respond(200, [{'id': value, 'success': True} for value in body['ids']])
                if self.command == 'POST' and parsed.path == '/api/assets':
                    message = BytesParser(policy=policy.default).parsebytes(
                        ('Content-Type: ' + self.headers['Content-Type'] + '\r\nMIME-Version: 1.0\r\n\r\n').encode() + raw)
                    parts = {p.get_param('name', header='Content-Disposition'): p.get_payload(decode=True)
                             for p in message.iter_parts()}
                    data = parts['assetData']
                    if stream_hash(io.BytesIO(data))['sha1'] != self.headers.get('x-immich-checksum'):
                        return self.respond(400, {})
                    id = api.add_asset(owner, data)
                    api.assets[id]['originalFileName'] = parts['filename'].decode()
                    return self.respond(201, {'id': id, 'status': 'created'})
                return self.respond(404, {})

            do_GET = handle_request
            do_POST = handle_request
            do_PUT = handle_request

        return Handler


class LocalAPITests(unittest.TestCase):
    def setUp(self):
        self.api = LocalAPI()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self.api.handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.url = f'http://127.0.0.1:{self.server.server_port}/api'

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def command(self, state, command, yandex):
        with patch('yandex_immich_cleanup.cli.Yandex', return_value=yandex), \
             patch('sys.stdout', new_callable=io.StringIO):
            execute(parser().parse_args(['--state-dir', str(state), command]))

    def test_three_independent_profiles_end_to_end_and_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            profiles = []
            for index in range(1, 4):
                owner, token = self.api.add_owner(index)
                state = private_dir(Path(directory) / f'profile-{index}')
                config = {**CONFIG, 'immich_url': self.url, 'allow_http_immich': True,
                          'immich_key': token, 'yandex_token': f'synthetic-yandex-{index}'}
                save(state / 'config.json', config)
                original, unique = item(data=b'existing original'), item('уникальное.JPG', f'unique {index}'.encode())
                yandex = FakeYandex([original, unique])
                yandex.account = lambda index=index: f'yandex-account-{index}'
                yandex.contents[unique['path']] = f'unique {index}'.encode()
                profiles.append((state, owner, yandex, config))
            for state, owner, yandex, config in profiles:
                self.command(state, 'inventory', yandex)
                if state != profiles[0][0]:
                    # A foreign cache is discarded, never trusted across profiles.
                    save(state / 'hash-cache.json', load(profiles[0][0] / 'hash-cache.json'))
                self.command(state, 'compare', yandex)
                report = load(state / 'comparison.json')
                self.assertEqual(report['summary'], {'verified': {'count': 1, 'bytes': len(b'existing original')},
                    'unmatched': {'count': 1, 'bytes': len(b'unique 1')}})
                self.assertTrue(all(m['asset']['ownerId'] == owner for row in report['rows'] for m in row['matches']))
                self.assertEqual(yandex.downloads, [])
                self.assertEqual(yandex.deletes, [])
                self.command(state, 'import', yandex)
                self.assertEqual(yandex.downloads, [item('уникальное.JPG')['path']])
                self.assertEqual(yandex.deletes, [])
                previous_hashes = sum(e[0] == 'hash' and e[1] == owner for e in self.api.events)
                remove = yandex.delete
                def checked_remove(value, permanent, owner=owner, remove=remove):
                    event = self.api.events[-1]
                    self.assertEqual(event[:2], ('hash', owner))
                    self.assertEqual(stream_hash(io.BytesIO(self.api.data[event[2]]))['md5'], value['md5'])
                    self.api.events.append(('delete', owner, value['path']))
                    return remove(value, permanent)
                yandex.delete = checked_remove
                self.command(state, 'apply', yandex)
                self.assertGreaterEqual(sum(e[0] == 'hash' and e[1] == owner for e in self.api.events), previous_hashes + 2)
                self.assertEqual(yandex.inventory(), [])
                summary = load(state / 'apply-results.json')['summary']
                self.assertEqual(summary['confirmed_removed'], 2)
                for event in map(json.loads, (state / 'deletions.jsonl').read_text().splitlines()):
                    self.assertEqual(event['job_id'], summary['job_id'])
                    if event['status'] == 'intent':
                        self.assertEqual(self.api.assets[event['asset_id']]['ownerId'], owner)
                for entry in load(state / 'hash-cache.json')['assets'].values():
                    self.assertEqual(entry['identity']['ownerId'], owner)
            # Cross-profile results and a changed API-key owner must fail before deletion.
            first, second = profiles[:2]
            second_state, second_owner, second_yandex, second_config = second
            own_report = load(second_state / 'comparison.json')
            save(second_state / 'comparison.json', load(first[0] / 'comparison.json'))
            with self.assertRaises(Failure):
                self.command(second_state, 'apply', second_yandex)
            save(second_state / 'comparison.json', own_report)
            save(second_state / 'config.json', {**second_config, 'immich_key': first[3]['immich_key']})
            with self.assertRaises(Failure):
                self.command(second_state, 'apply', second_yandex)
            save(second_state / 'config.json', second_config)
            imported = load(first[0] / 'imports.json')
            save(second_state / 'imports.json', imported)
            with self.assertRaises(Failure):
                self.command(second_state, 'apply', second_yandex)
            with locked(second_state), self.assertRaises(Failure):
                self.command(second_state, 'status', second_yandex)
            # Yandex's credentials are never sent to the local Immich endpoint.
            self.assertTrue(all(token.startswith('synthetic-immich-') for _, _, token in self.api.requests))

    def test_local_http_bypasses_proxy_and_refuses_credential_redirect(self):
        owner, token = self.api.add_owner(1)
        proxy_requests = []
        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                proxy_requests.append((self.path, self.headers.get('x-api-key')))
                self.send_response(502)
                self.end_headers()
        proxy = ThreadingHTTPServer(('127.0.0.1', 0), Proxy)
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        try:
            proxy_url = f'http://127.0.0.1:{proxy.server_port}'
            self.api.redirect_url = proxy_url + '/stolen'
            with patch.dict('os.environ', {'http_proxy': proxy_url, 'https_proxy': proxy_url,
                            'HTTP_PROXY': proxy_url, 'HTTPS_PROXY': proxy_url, 'NO_PROXY': '', 'no_proxy': ''}), \
                 patch('urllib.request.proxy_bypass', return_value=False):
                direct = HTTP(use_env_proxy=False)
                self.assertEqual(Immich(self.url, token, direct).authenticate(), owner)
                with self.assertRaises(Failure):
                    direct.json('Immich', self.url + '/redirect', headers={'x-api-key': token})
                self.assertEqual(proxy_requests, [])
                # The default transport still honors proxies for ordinary clients.
                default = HTTP(sleep=lambda _: None)
                with self.assertRaises(Failure):
                    default.json('Example', self.url + '/users/me', retry=False)
                self.assertEqual(len(proxy_requests), 1)
        finally:
            proxy.shutdown()
            proxy.server_close()
            thread.join(timeout=5)

    def test_https_keeps_standard_certificate_verification(self):
        for transport in (HTTP(), HTTP(use_env_proxy=False)):
            handlers = [h for h in transport.api.handlers if isinstance(h, urllib.request.HTTPSHandler)]
            self.assertEqual(len(handlers), 1)
            context = handlers[0]._context or ssl.create_default_context()
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)


if __name__ == '__main__':
    unittest.main()
