"""Frozen inventories, exact-content comparison, import, and guarded deletion."""
import csv
import io
import json
import os
from pathlib import Path
import tempfile
import uuid

from .common import (AuthError, Failure, RemoteError, TransportError, asset_identity,
                     checksum, content_matches, digest, eligible, load, now,
                     same_resource, save, seal, unseal, valid_file)

MEDIA = frozenset('jpg jpeg png gif webp avif heic heif tiff tif bmp jxl dng cr2 cr3 nef arw raf rw2 orf pef srw '
                  'mp4 mov m4v avi mkv webm mts m2ts 3gp mpg mpeg'.split())


def counts(rows):
    result = {}
    for row in rows:
        value = result.setdefault(row['status'], {'count': 0, 'bytes': 0})
        value['count'] += 1
        size = row['yandex'].get('size')
        value['bytes'] += size if type(size) is int and size >= 0 else 0
    return result


def write_csv(path, rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(['path', 'bytes', 'status', 'reason', 'immich_asset_ids', 'md5', 'sha256'])
    for row in rows:
        item = row['yandex']
        # Prefix textual fields that spreadsheets might interpret as formulas.
        values = [item['path'], item.get('size'), row['status'], row.get('reason', ''),
                  ','.join(m['asset']['id'] for m in row.get('matches', [])), item.get('md5'), item.get('sha256')]
        writer.writerow(["'" + v if isinstance(v, str) and v.startswith(('=', '+', '-', '@', '\t', '\r')) else v for v in values])
    fd, temporary = tempfile.mkstemp(dir=Path(path).parent)
    try:
        with os.fdopen(fd, 'w', newline='') as output:
            output.write(stream.getvalue())
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Journal:
    """Append-only intent/outcome log; repairs only an interrupted final write."""
    def __init__(self, path):
        self.path, self.index, self.intents = Path(path), {}, set()
        if not self.path.exists():
            return
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            data = stream.read()
        valid = 0
        lines = data.splitlines(keepends=True)
        for n, line in enumerate(lines):
            try:
                event = json.loads(line)
                self.remember(event)
            except (ValueError, KeyError, TypeError):
                if n != len(lines) - 1 or line.endswith(b'\n'):
                    raise Failure('Corrupt deletion journal') from None
                with self.path.open('r+b') as stream:
                    stream.truncate(valid)
                return
            valid += len(line)
        if data and not data.endswith(b'\n'):
            with self.path.open('ab') as stream:
                stream.write(b'\n')
                stream.flush()
                os.fsync(stream.fileno())

    def remember(self, event):
        key = event['job_id'], event['path']
        self.index[key] = event
        if event['status'] == 'intent':
            self.intents.add(key)

    def append(self, job_id, path, status, **details):
        event = {'at': now(), 'job_id': job_id, 'path': path, 'status': status, **details}
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        self.remember(event)
        return event

    def latest(self, job_id, path):
        return self.index.get((job_id, path))


class Workflow:
    def __init__(self, config, state, yandex, immich, progress=print):
        self.config, self.state, self.yandex, self.immich = config, Path(state), yandex, immich
        self.progress = progress
        self.context = None

    def authenticate(self):
        self.context = {key: self.config[key] for key in ('immich_url', 'yandex_folder', 'immich_album')}
        self.context.update(immich_owner=self.immich.authenticate(), yandex_owner=self.yandex.account())

    def base(self, kind):
        return {'schema': 1, 'kind': kind, 'context': self.context, 'created_at': now(), 'complete': True}

    def read_manifest(self, name, kind):
        report = unseal(load(self.state / name), kind)
        if report['context'] != self.context:
            raise Failure('Account, server, source folder, or album differs from this manifest')
        items = report['files'] if kind == 'inventory' else [r['yandex'] for r in report['rows']]
        paths = [item['path'] for item in items]
        if len(set(paths)) != len(paths):
            raise Failure('Duplicate manifest path')
        return report

    def inventory(self):
        result = seal({**self.base('inventory'), 'files': self.yandex.inventory()})
        save(self.state / 'inventory.json', result)
        return {'files': len(result['files']), 'bytes': sum(f.get('size', 0) for f in result['files'])}

    def compare(self):
        inventory = self.read_manifest('inventory.json', 'inventory')
        sizes = {f.get('size') for f in inventory['files'] if type(f.get('size')) is int and f['size'] > 0}
        cache_path = self.state / 'hash-cache.json'
        cache = load(cache_path) if cache_path.exists() else {'context': self.context, 'assets': {}}
        if cache.get('context') != self.context:
            cache = {'context': self.context, 'assets': {}}
        index, errors, uncertain_sizes, unknown_error = {}, [], set(), False
        assets = self.immich.catalog() if sizes else []
        try:
            for number, asset in enumerate(assets, 1):
                size = (asset.get('exifInfo') or {}).get('fileSizeInByte')
                if type(size) is int and size not in sizes:
                    continue
                try:
                    fresh = self.immich.asset(asset['id'])
                    signature = asset_identity(fresh)
                    entry = cache['assets'].get(fresh['id'], {})
                    if entry.get('identity') != signature or (entry.get('hashes') or {}).get('sha1') != checksum(fresh):
                        hashes = self.immich.hashes(fresh)
                        entry = {'identity': signature, 'hashes': hashes}
                        cache['assets'][fresh['id']] = entry
                    hashes = entry['hashes']
                    index.setdefault((hashes['size'], hashes['md5']), []).append({'asset': signature, 'hashes': hashes})
                except AuthError:
                    raise
                except Failure as error:
                    errors.append({'asset_id': asset['id'], 'reason': str(error)})
                    if type(size) is int:
                        uncertain_sizes.add(size)
                    else:
                        unknown_error = True
                if number % 50 == 0:
                    save(cache_path, cache)
                    self.progress(f'Inspected {number}/{len(assets)} Immich originals')
        finally:
            save(cache_path, cache)
        rows = []
        for item in inventory['files']:
            row = {'yandex': item, 'status': 'unmatched', 'matches': []}
            try:
                valid_file(item, self.yandex.root)
                if item['size'] == 0:
                    row.update(status='empty', reason='Zero-byte source; never imported or deleted automatically')
                else:
                    row['matches'] = [m for m in index.get((item['size'], item['md5'].lower()), [])
                                      if content_matches(item, m['hashes'])]
                    if row['matches']:
                        row['status'] = 'verified'
                    elif unknown_error or item['size'] in uncertain_sizes:
                        row.update(status='uncertain', reason='A candidate Immich original could not be verified')
            except Failure as error:
                row.update(status='uncertain', reason=str(error))
            rows.append(row)
        report = seal({**self.base('comparison'), 'inventory_id': inventory['manifest_id'],
                       'rows': rows, 'errors': errors, 'summary': counts(rows)})
        save(self.state / 'comparison.json', report)
        write_csv(self.state / 'comparison.csv', rows)
        return report['summary']

    def verified_match(self, item, match):
        saved = match['asset']
        if saved.get('ownerId') != self.immich.owner:
            raise Failure('Supporting asset belongs to another account')
        fresh = self.immich.asset(saved['id'])
        if checksum(fresh) != checksum(saved):
            raise Failure('Supporting Immich original changed')
        hashes = self.immich.hashes(fresh, item['size'])
        if not content_matches(item, hashes):
            raise Failure('Original contents do not match Yandex')
        return {'asset': asset_identity(fresh), 'hashes': hashes}

    def import_unique(self):
        report = self.read_manifest('comparison.json', 'comparison')
        path = self.state / 'imports.json'
        result = load(path) if path.exists() else {
            'comparison_id': report['manifest_id'], 'context': self.context, 'files': {}, 'complete': False}
        if result.get('comparison_id') != report['manifest_id'] or result.get('context') != self.context:
            raise Failure('Existing import belongs to another comparison; use its original manifest or a new state directory')
        result['album_id'] = self.immich.album(self.config['immich_album'], result.get('album_id'))
        save(path, result)
        rows = [r for r in report['rows'] if r['status'] == 'unmatched']
        for number, candidate in enumerate(rows, 1):
            item = candidate['yandex']
            row = result['files'].setdefault(item['path'], {})
            try:
                valid_file(item, self.yandex.root)
                if item['size'] == 0 or item['name'].rsplit('.', 1)[-1].lower() not in MEDIA:
                    row.update(status='skipped', reason='Empty or unsupported media type')
                    continue
                if not same_resource(item, self.yandex.metadata(item['path'])):
                    raise Failure('Yandex source changed since comparison')
                if not row.get('asset_id'):
                    with tempfile.TemporaryFile(dir=self.state) as source:
                        hashes = self.yandex.download(item, source)
                        if not content_matches(item, hashes):
                            raise Failure('Downloaded Yandex contents do not match its metadata')
                        row.update(asset_id=self.immich.upload(item, source, hashes, self.state), status='uploaded',
                                   download_hashes=hashes)
                        # Persist the upload ID before any later operation can fail.
                        save(path, result)
                for attempt in range(5):
                    try:
                        fresh = self.immich.asset(row['asset_id'])
                        match = self.verified_match(item, {'asset': asset_identity(fresh)})
                        break
                    except AuthError:
                        raise
                    except Failure:
                        if attempt == 4:
                            raise
                        self.yandex.http.sleep(2)
                self.immich.add_to_album(result['album_id'], row['asset_id'])
                row.update(status='verified', match=match, verified_at=now())
                row.pop('reason', None)
            except AuthError:
                raise
            except Failure as error:
                row.update(status='error', reason=str(error))
            finally:
                save(path, result)
                self.progress(f'Import {number}/{len(rows)}: {row.get("status", "interrupted")}')
        result.update(complete=not any(r['status'] == 'error' for r in result['files'].values()), finished_at=now())
        save(path, result)
        statuses = {}
        for value in result['files'].values():
            statuses[value['status']] = statuses.get(value['status'], 0) + 1
        if not result['complete']:
            raise Failure('Some imports failed; private imports.json records details; rerun import to resume')
        return {'files': statuses, 'album_id': result['album_id']}

    def selection(self):
        report = self.read_manifest('comparison.json', 'comparison')
        imports_path = self.state / 'imports.json'
        imports = load(imports_path) if imports_path.exists() else None
        if imports and (imports.get('comparison_id') != report['manifest_id'] or imports.get('context') != self.context):
            raise Failure('Import results do not belong to this comparison')
        rows = []
        for row in report['rows']:
            item = row['yandex']
            imported = (imports or {}).get('files', {}).get(item['path'])
            matches = row.get('matches', []) if row['status'] == 'verified' else []
            if row['status'] == 'unmatched' and imported and imported.get('status') == 'verified':
                matches = [imported['match']]
            if not matches:
                continue
            valid_file(item, self.yandex.root)
            if item['size'] == 0:
                raise Failure('Zero-byte sources cannot support automatic deletion')
            for match in matches:
                if not eligible(match['asset'], self.immich.owner) or not content_matches(item, match['hashes']):
                    raise Failure('Invalid supporting evidence')
                if match['hashes'].get('sha1') != checksum(match['asset']):
                    raise Failure('Inconsistent supporting checksum')
                uuid.UUID(match['asset']['id'])
            rows.append({'yandex': item, 'matches': matches})
        return report, rows

    def remove_one(self, item, matches, journal, job, permanent, delay):
        latest = journal.latest(job, item['path'])
        current = self.yandex.metadata(item['path'])
        if latest and latest.get('operation'):
            self.yandex.wait(latest['operation'])
            if self.yandex.metadata(item['path']) is None:
                return 'deleted-reconciled'
            raise Failure('Completed operation left source present; retained')
        if current is None:
            return 'deleted-reconciled' if (job, item['path']) in journal.intents else 'already-absent'
        if not same_resource(item, current):
            raise Failure('Yandex source changed; retained')
        verified = None
        for match in matches:
            try:
                verified = self.verified_match(item, match)
                break
            except AuthError:
                raise
            except Failure:
                continue
        if not verified:
            raise Failure('No matching Immich original is currently available; retained')
        if not same_resource(item, self.yandex.metadata(item['path'])):
            raise Failure('Yandex source changed during verification; retained')
        journal.append(job, item['path'], 'intent', md5=item['md5'], asset_id=verified['asset']['id'])
        status, response = self.yandex.delete(item, permanent)
        if status == 202:
            operation = (response or {}).get('href')
            if not isinstance(operation, str):
                raise Failure('Missing asynchronous operation URL')
            journal.append(job, item['path'], 'pending', operation=operation)
            self.yandex.wait(operation)
        elif status != 204:
            raise Failure('Unexpected deletion response')
        return 'deleted'

    def apply(self, *, permanent=False, delay=3):
        report, rows = self.selection()
        job = digest({'comparison_id': report['manifest_id'], 'permanent': permanent})
        journal = Journal(self.state / 'deletions.jsonl')
        outcomes, remaining, failure = [], None, None
        try:
            for number, row in enumerate(rows, 1):
                item, detail = row['yandex'], {}
                previous = journal.latest(job, item['path'])
                if previous and previous['status'] in ('deleted', 'deleted-reconciled', 'already-absent'):
                    outcomes.append(previous)
                    continue
                if number > 1:
                    self.yandex.http.sleep(delay)
                status = 'error'
                for attempt in range(6):
                    try:
                        status = self.remove_one(item, row['matches'], journal, job, permanent, delay)
                        break
                    except AuthError as error:
                        if error.status != 401 or attempt == 5:
                            raise
                        self.progress(f'HTTP 401: recovery {attempt + 1}/5 after 10 seconds')
                        self.yandex.http.sleep(10)
                    except (TransportError, RemoteError) as error:
                        if isinstance(error, RemoteError) and error.status not in (429, 500, 502, 503, 504):
                            detail = {'reason': str(error)}
                            break
                        # Restart from metadata reconciliation and fresh hash verification.
                        if attempt == 5:
                            raise
                        self.yandex.http.sleep(max(delay, 2 ** attempt))
                    except Failure as error:
                        detail = {'reason': str(error)}
                        break
                latest = journal.latest(job, item['path'])
                if status == 'error' and latest and latest.get('operation'):
                    detail['operation'] = latest['operation']
                outcomes.append(journal.append(job, item['path'], status, **detail))
                self.progress(f'Cleanup {number}/{len(rows)}: {status}')
            remaining = self.yandex.inventory()
        except (Failure, KeyboardInterrupt) as error:
            failure = error
        finally:
            paths = {f['path'] for f in remaining} if remaining is not None else None
            current = [journal.latest(job, r['yandex']['path']) for r in rows]
            current = [e for e in current if e]
            deleted = [e for e in current if e['status'] in ('deleted', 'deleted-reconciled')]
            summary = {'job_id': job, 'permanent': permanent, 'at': now(), 'rescan_complete': paths is not None,
                       'selected_files': len(rows),
                       'confirmed_removed': sum(e['path'] not in paths for e in deleted) if paths is not None else None,
                       'remaining_files': len(remaining) if remaining is not None else None,
                       'remaining_bytes': sum(f['size'] for f in remaining) if remaining is not None else None,
                       'errors': sum(e['status'] == 'error' for e in current),
                       'already_absent': sum(e['status'] == 'already-absent' for e in current),
                       'reappeared': [e['path'] for e in deleted if e['path'] in paths] if paths is not None else None}
            summary['complete'] = failure is None and paths is not None and not summary['errors'] and not summary['reappeared']
            if failure:
                summary['stopped_reason'] = str(failure) if isinstance(failure, Failure) else 'Interrupted'
            save(self.state / 'apply-results.json', {'summary': summary, 'outcomes': current})
            if remaining is not None:
                save(self.state / 'inventory-after.json', seal({**self.base('inventory'), 'files': remaining}))
        if failure:
            raise failure
        if summary['errors'] or summary['reappeared']:
            raise Failure('Some sources were retained or reappeared; inspect private apply-results.json')
        return summary
