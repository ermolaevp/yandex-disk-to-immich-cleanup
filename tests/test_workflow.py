"""Synthetic offline end-to-end tests. No production accounts or media."""
import base64
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from yandex_immich_cleanup.common import (AuthError, Failure, TransportError, checksum,
    load, private_dir, save, seal, stream_hash)
from yandex_immich_cleanup.workflow import Journal, Workflow, write_csv

OWNER = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'
ASSET = '00000000-0000-4000-8000-000000000003'
ROOT = 'disk:/Camera'
CONFIG = {'immich_url': 'https://photos.example.test/api', 'yandex_folder': ROOT,
          'immich_album': 'Imported', 'immich_key': 'synthetic-key', 'yandex_token': 'synthetic-token'}


def item(name='photo.jpg', data=b'original image', **extra):
    return {'path': ROOT + '/' + name, 'name': name.rsplit('/', 1)[-1], 'type': 'file',
            'size': len(data), 'md5': hashlib.md5(data).hexdigest(), 'sha256': hashlib.sha256(data).hexdigest(),
            'created': '2000-01-01T00:00:00Z', 'modified': '2000-01-01T00:00:00Z', 'resource_id': name, **extra}


def asset(data=b'original image', id=ASSET, owner=OWNER, **extra):
    return {'id': id, 'ownerId': owner, 'checksum': base64.b64encode(hashlib.sha1(data).digest()).decode(),
            'updatedAt': '2000-01-01T00:00:00Z', 'isTrashed': False, 'isOffline': False,
            'hasMetadata': True, 'originalFileName': 'renamed.jpg',
            'exifInfo': {'fileSizeInByte': len(data)}, **extra}


class FakeYandex:
    def __init__(self, items):
        self.root, self.http = ROOT, Mock()
        self.files = {i['path']: copy.deepcopy(i) for i in items}
        self.deletes, self.downloads, self.contents = [], [], {}
        self.lose_reply = False
        self.unauthorized = 0
        self.pending = False

    def account(self):
        return 'synthetic-account'

    def inventory(self):
        return list(copy.deepcopy(self.files).values())

    def metadata(self, path):
        return copy.deepcopy(self.files.get(path))

    def delete(self, value, permanent):
        self.deletes.append((copy.deepcopy(value), permanent))
        if self.unauthorized:
            self.unauthorized -= 1
            raise AuthError('Yandex', 401)
        del self.files[value['path']]
        if self.lose_reply:
            self.lose_reply = False
            raise TransportError('Yandex: lost response')
        if self.pending:
            return 202, {'href': 'https://cloud-api.yandex.net/v1/disk/operations/synthetic'}
        return 204, None

    def wait(self, url):
        pass

    def download(self, value, output):
        self.downloads.append(value['path'])
        data = self.contents[value['path']]
        output.write(data)
        return stream_hash(io.BytesIO(data))


class FakeImmich:
    def __init__(self, entries):
        self.owner = OWNER
        self.assets = {a['id']: copy.deepcopy(a) for a, _ in entries}
        self.contents = {a['id']: data for a, data in entries}
        self.hash_calls, self.uploads, self.members = [], [], set()
        self.missing, self.unreadable = set(), set()
        self.lose_upload_reply = False

    def authenticate(self):
        return self.owner

    def catalog(self):
        return [copy.deepcopy(a) for a in self.assets.values() if a['ownerId'] == self.owner]

    def asset(self, id):
        if id in self.missing or id not in self.assets:
            raise Failure('Missing original')
        a = self.assets[id]
        if a['ownerId'] != self.owner or a['isTrashed'] or a['isOffline']:
            raise Failure('Ineligible original')
        return copy.deepcopy(a)

    def hashes(self, value, expected=None):
        self.hash_calls.append(value['id'])
        if value['id'] in self.unreadable:
            raise Failure('Unreadable original')
        result = stream_hash(io.BytesIO(self.contents[value['id']]), expected)
        if result['sha1'] != checksum(value):
            raise Failure('Immich checksum mismatch')
        return result

    def album(self, name, saved_id=None):
        return '00000000-0000-4000-8000-000000000004'

    def add_to_album(self, album, id):
        self.members.add(id)

    def upload(self, value, source, hashes, state):
        source.seek(0)
        data = source.read()
        for id, original in self.contents.items():
            if original == data and self.assets[id]['ownerId'] == self.owner:
                return id
        id = f'00000000-0000-4000-8000-{len(self.assets) + 10:012d}'
        self.assets[id] = asset(data, id)
        self.contents[id] = data
        self.uploads.append(data)
        if self.lose_upload_reply:
            self.lose_upload_reply = False
            raise TransportError('Immich: upload reply lost')
        return id


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = private_dir(Path(self.temp.name) / 'state')
        self.y = FakeYandex([item()])
        self.i = FakeImmich([(asset(), b'original image')])
        self.w = Workflow(copy.deepcopy(CONFIG), self.state, self.y, self.i, Mock())
        self.w.authenticate()

    def compare(self):
        self.w.inventory()
        return self.w.compare()

    def test_inventory_compare_do_not_delete_or_download_yandex_media(self):
        self.assertEqual(self.compare()['verified']['count'], 1)
        self.assertEqual(self.y.deletes, [])
        self.assertEqual(self.y.downloads, [])

    def test_renamed_identical_and_same_name_different_contents(self):
        other = item('nested/photo.jpg', b'different data')
        self.y.files[other['path']] = other
        result = self.compare()
        self.assertEqual(result['verified']['count'], 1)
        self.assertEqual(result['unmatched']['count'], 1)

    def test_other_account_never_supports_deletion(self):
        self.i.assets[ASSET]['ownerId'] = OTHER
        self.assertEqual(self.compare()['unmatched']['count'], 1)
        self.assertEqual(self.w.apply()['confirmed_removed'], 0)
        self.assertEqual(self.y.deletes, [])

    def test_unique_import_and_delete_full_workflow(self):
        data = b'a unique original'
        unique = item('уникальное фото.JPG', data)
        self.y.files[unique['path']] = unique
        self.y.contents[unique['path']] = data
        empty = item('empty.jpg', b'')
        self.y.files[empty['path']] = empty
        self.compare()
        imported = self.w.import_unique()
        self.assertEqual(imported['files'], {'verified': 1})
        self.assertEqual(self.i.uploads, [data])
        self.assertEqual(self.y.deletes, [])
        result = self.w.apply(permanent=True)
        self.assertEqual(result['confirmed_removed'], 2)
        self.assertEqual(result['remaining_files'], 1)
        self.assertEqual(self.y.inventory(), [empty])
        self.assertTrue(all(permanent for _, permanent in self.y.deletes))

    def test_hash_missing_or_inconsistent(self):
        self.y.files[item()['path']]['md5'] = None
        self.assertEqual(self.compare()['uncertain']['count'], 1)
        self.w.apply()
        self.assertFalse(self.y.deletes)

    def test_changed_yandex_manifest_is_retained(self):
        self.compare()
        self.y.files[item()['path']]['resource_id'] = 'replaced'
        with self.assertRaises(Failure):
            self.w.apply(permanent=True)
        self.assertFalse(self.y.deletes)

    def test_changed_immich_original_is_retained(self):
        self.compare()
        self.i.contents[ASSET] = b'changed original'
        with self.assertRaises(Failure):
            self.w.apply()
        self.assertFalse(self.y.deletes)

    def test_unavailable_or_offline_original_is_retained(self):
        for field in ('isOffline', 'isTrashed'):
            with self.subTest(field=field):
                self.i.assets[ASSET][field] = False
                self.compare()
                self.i.assets[ASSET][field] = True
                with self.assertRaises(Failure):
                    self.w.apply()
                self.assertFalse(self.y.deletes)
                self.i.assets[ASSET][field] = False

    def test_multiple_matches_one_missing(self):
        id2 = '00000000-0000-4000-8000-000000000005'
        self.i.assets[id2] = asset(id=id2)
        self.i.contents[id2] = b'original image'
        self.compare()
        self.i.missing.add(ASSET)
        self.assertEqual(self.w.apply()['confirmed_removed'], 1)

    def test_unreadable_candidate_makes_unmatched_uncertain(self):
        self.i.unreadable.add(ASSET)
        self.assertEqual(self.compare()['uncertain']['count'], 1)

    def test_changed_account_server_folder_or_album_rejected(self):
        self.compare()
        for field in ('immich_owner', 'yandex_owner', 'immich_url', 'yandex_folder', 'immich_album'):
            old = self.w.context[field]
            self.w.context[field] = 'different'
            with self.subTest(field=field), self.assertRaises(Failure):
                self.w.apply()
            self.w.context[field] = old
        self.assertFalse(self.y.deletes)

    def test_tampered_manifest_rejected(self):
        self.compare()
        p = self.state / 'comparison.json'
        report = load(p)
        report['rows'][0]['yandex']['size'] += 1
        save(p, report)
        with self.assertRaises(Failure):
            self.w.apply()
        self.assertFalse(self.y.deletes)

    def test_delete_ambiguous_response_reconciles(self):
        self.compare()
        self.y.lose_reply = True
        self.assertEqual(self.w.apply()['confirmed_removed'], 1)
        self.assertEqual(len(self.y.deletes), 1)
        self.assertEqual(self.w.apply()['confirmed_removed'], 1)
        self.assertEqual(len(self.y.deletes), 1)

    def test_401_retry_reverifies_and_resets_per_file(self):
        self.compare()
        self.i.hash_calls.clear()
        self.y.unauthorized = 2
        self.assertEqual(self.w.apply()['confirmed_removed'], 1)
        self.assertEqual(len(self.y.deletes), 3)
        self.assertEqual(len(self.i.hash_calls), 3)
        self.assertEqual(self.y.http.sleep.call_args_list.count(((10,), {})), 2)

    def test_401_retry_limit_stops(self):
        self.compare()
        self.y.unauthorized = 10
        with self.assertRaises(AuthError):
            self.w.apply()
        self.assertEqual(len(self.y.deletes), 6)
        self.assertFalse(load(self.state / 'apply-results.json')['summary']['rescan_complete'])

    def test_async_operation(self):
        self.compare()
        self.y.pending = True
        self.assertEqual(self.w.apply()['confirmed_removed'], 1)

    def test_async_operation_polled_after_interrupted_response(self):
        self.compare()
        self.y.pending = True
        self.y.wait = Mock(side_effect=[TransportError('Yandex: polling interrupted'), None])
        self.assertEqual(self.w.apply()['confirmed_removed'], 1)
        self.assertEqual(self.y.wait.call_count, 2)
        self.assertEqual(len(self.y.deletes), 1)

    def test_403_stops_without_retrying_deletion(self):
        self.compare()
        self.y.delete = Mock(side_effect=AuthError('Yandex', 403))
        with self.assertRaises(AuthError):
            self.w.apply()
        self.assertEqual(self.y.delete.call_count, 1)

    def test_import_lost_reply_deduplicates_on_resume(self):
        self.i.assets.clear()
        self.i.contents.clear()
        self.y.contents[item()['path']] = b'original image'
        self.compare()
        self.i.lose_upload_reply = True
        with self.assertRaises(Failure):
            self.w.import_unique()
        self.w.import_unique()
        self.assertEqual(len(self.i.uploads), 1)
        self.assertEqual(len(self.i.members), 1)
        self.assertFalse(self.y.deletes)

    def test_download_hash_mismatch_prevents_upload(self):
        self.i.assets.clear()
        self.i.contents.clear()
        self.y.contents[item()['path']] = b'bad download'
        self.compare()
        with self.assertRaises(Failure):
            self.w.import_unique()
        self.assertFalse(self.i.uploads)
        self.assertFalse(self.y.deletes)

    def test_default_is_trash_with_md5_guard(self):
        self.compare()
        self.w.apply()
        value, permanent = self.y.deletes[0]
        self.assertFalse(permanent)
        self.assertEqual(value['md5'], item()['md5'])

    def test_cache_avoids_repeat_stream_but_apply_rehashes(self):
        self.compare()
        calls = len(self.i.hash_calls)
        self.w.compare()
        self.assertEqual(len(self.i.hash_calls), calls)
        self.w.apply()
        self.assertGreater(len(self.i.hash_calls), calls)

    def test_unsupported_file_remains_on_source(self):
        self.i.assets.clear()
        self.i.contents.clear()
        text = item('document.txt')
        self.y.files = {text['path']: text}
        self.compare()
        self.assertEqual(self.w.import_unique()['files'], {'skipped': 1})
        self.w.apply()
        self.assertFalse(self.y.deletes)

    def test_reports_are_private_and_csv_safe(self):
        self.compare()
        for path in self.state.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        write_csv(self.state / 'test.csv', [{'yandex': item(), 'status': 'uncertain', 'reason': '=formula'}])
        self.assertIn("'=formula", (self.state / 'test.csv').read_text())


class JournalTests(unittest.TestCase):
    def test_torn_final_line_is_repaired_and_resume_keeps_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'journal'
            journal = Journal(path)
            journal.append('job', '/file', 'intent')
            with path.open('ab') as stream:
                stream.write(b'{"interrupted":')
            restored = Journal(path)
            self.assertEqual(restored.latest('job', '/file')['status'], 'intent')
            self.assertIn(('job', '/file'), restored.intents)
            restored.append('job', '/file', 'deleted-reconciled')
            self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_complete_corrupt_line_is_not_silently_discarded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'journal'
            path.write_text('broken\n')
            with self.assertRaises(Failure):
                Journal(path)


if __name__ == '__main__':
    unittest.main()
