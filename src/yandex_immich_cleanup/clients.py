"""REST-only clients. Credentials never cross service/redirect boundaries."""
import datetime as dt
from http.client import HTTPException
import json
import mimetypes
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .common import (AuthError, Failure, RemoteError, TransportError, asset_identity,
                     checksum, eligible, same_resource, scoped, stream_hash, valid_file)

YANDEX_API = 'https://cloud-api.yandex.net/v1/disk'
FIELDS = 'path,name,type,size,created,modified,md5,sha256,resource_id'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Failure('API redirects are forbidden; configure the canonical API URL')


def trusted_download(url):
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ''
        safe = (parsed.scheme == 'https' and not parsed.username and not parsed.password
                and parsed.port in (None, 443) and not parsed.fragment
                and any(host.endswith('.' + domain) for domain in ('yandex.ru', 'yandex.net')))
    except ValueError:
        safe = False
    if not safe:
        raise Failure('Untrusted Yandex media URL')
    return url


class DownloadRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        trusted_download(newurl)
        if req.get_method() != 'GET':
            raise Failure('Only GET media redirects are allowed')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class HTTP:
    def __init__(self, sleep=time.sleep, *, use_env_proxy=True):
        self.sleep = sleep
        def opener(redirect):
            handlers = [redirect]
            if not use_env_proxy:
                handlers.insert(0, urllib.request.ProxyHandler({}))
            return urllib.request.build_opener(*handlers)
        self.api = opener(NoRedirect())
        self.downloads = opener(DownloadRedirect())

    def open(self, service, url, method='GET', headers=None, data=None, *, retry=True, media=False):
        # Media endpoints are read-only. DELETE always reconciles in the workflow.
        for attempt in range(6):
            if hasattr(data, 'seek'):
                data.seek(0)
            request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
            try:
                return (self.downloads if media else self.api).open(request, timeout=180)
            except urllib.error.HTTPError as error:
                status = error.code
                retry_after = error.headers.get('Retry-After', '')
                error.close()
                if status in (401, 403):
                    if status == 401 and retry and attempt < 5:
                        self.sleep(10)
                        continue
                    raise AuthError(service, status) from None
                if not retry or status not in (429, 500, 502, 503, 504) or attempt == 5:
                    raise RemoteError(service, status) from None
                delay = min(60, int(retry_after)) if retry_after.isdigit() else min(30, 2 ** attempt)
            except (urllib.error.URLError, OSError, HTTPException):
                if not retry or attempt == 5:
                    raise TransportError(service + ': network request failed') from None
                delay = min(30, 2 ** attempt)
            self.sleep(delay)

    def json(self, service, url, method='GET', headers=None, data=None, retry=True):
        try:
            with self.open(service, url, method, headers, data, retry=retry) as response:
                body = response.read(16 * 1024 * 1024 + 1)
                if len(body) > 16 * 1024 * 1024:
                    raise Failure(service + ': JSON response too large')
                return response.status, json.loads(body) if body else None
        except (ValueError, UnicodeError):
            raise Failure(service + ': invalid JSON response') from None
        except (OSError, HTTPException):
            raise TransportError(service + ': interrupted response') from None

    def hashes(self, service, url, headers, expected=None, output=None, *, media=False):
        for attempt in range(5):
            try:
                if output:
                    output.seek(0)
                    output.truncate()
                with self.open(service, url, headers=headers, media=media) as response:
                    return stream_hash(response, expected, output)
            except (OSError, HTTPException, TransportError):
                if attempt == 4:
                    raise TransportError(service + ': original stream interrupted') from None
                self.sleep(2 ** attempt)


class Yandex:
    def __init__(self, token, root, http, *, allow_downloads=False):
        self.root, self.http, self.allow_downloads = root, http, allow_downloads
        self.headers = {'Authorization': 'OAuth ' + token, 'Accept': 'application/json'}
        self.last_request = None

    def request(self, method, endpoint='/resources', params=None):
        allowed = method == 'GET' and endpoint in ('', '/resources')
        allowed |= method == 'DELETE' and endpoint == '/resources'
        allowed |= method == 'GET' and endpoint == '/resources/download' and self.allow_downloads
        allowed |= method == 'GET' and bool(re.fullmatch(r'/operations/[A-Za-z0-9_-]+', endpoint))
        if not allowed:
            raise Failure('Unsupported Yandex endpoint or media access disabled')
        if self.last_request is not None:
            self.http.sleep(max(0, 1 - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        url = YANDEX_API + endpoint
        if params:
            url += '?' + urllib.parse.urlencode(params)
        return self.http.json('Yandex', url, method, self.headers, retry=method == 'GET')

    def account(self):
        data = self.request('GET', '', {'fields': 'user.uid'})[1]
        value = (data.get('user') or {}).get('uid')
        if not isinstance(value, str) or not value:
            raise Failure('Yandex did not return an account identifier')
        return value

    def metadata(self, path):
        scoped(path, self.root, allow_root=True)
        try:
            return self.request('GET', params={'path': path, 'fields': FIELDS})[1]
        except RemoteError as error:
            if error.status == 404:
                return None
            raise

    def items(self, path):
        scoped(path, self.root, allow_root=True)
        offset, total, seen, first = 0, None, set(), None
        fields = FIELDS + ',_embedded.total,_embedded.offset,_embedded.limit,' + ','.join(
            '_embedded.items.' + key for key in FIELDS.split(','))
        while True:
            page = self.request('GET', params={'path': path, 'fields': fields,
                'sort': 'name', 'limit': 1000, 'offset': offset})[1]
            if page.get('path') != path or page.get('type') != 'dir':
                raise Failure('Yandex folder missing or changed type')
            if first is None:
                first = page
            elif any(first.get(k) != page.get(k) for k in ('path', 'resource_id', 'modified')):
                raise Failure('Yandex folder changed during pagination')
            embedded = page.get('_embedded', {})
            count, items = embedded.get('total'), embedded.get('items')
            if type(count) is not int or count < 0 or not isinstance(items, list) or embedded.get('offset') != offset:
                raise Failure('Invalid Yandex pagination')
            if total is None:
                total = count
            if count != total or (offset < total and not items) or offset + len(items) > total:
                raise Failure('Yandex enumeration changed or is incomplete')
            for item in items:
                scoped(item.get('path'), self.root)
                if item['path'].rsplit('/', 1)[0] != path or item['path'] in seen:
                    raise Failure('Unexpected or repeated Yandex directory entry')
                seen.add(item['path'])
                yield item
            offset += len(items)
            if offset == total:
                final = self.metadata(path)
                if not final or any(first.get(k) != final.get(k) for k in ('path', 'resource_id', 'modified')):
                    raise Failure('Yandex folder changed during enumeration')
                return

    def inventory(self):
        pending, files, visited = [self.root], [], set()
        while pending:
            path = pending.pop()
            if path in visited:
                raise Failure('Repeated Yandex folder')
            visited.add(path)
            for item in self.items(path):
                if item.get('type') == 'dir':
                    pending.append(item['path'])
                elif item.get('type') == 'file':
                    files.append(item)
                else:
                    raise Failure('Unknown Yandex resource type')
        return sorted(files, key=lambda x: x['path'])

    def delete(self, item, permanent):
        valid_file(item, self.root)
        return self.request('DELETE', params={'path': item['path'], 'md5': item['md5'],
                                             'permanently': str(permanent).lower()})

    def wait(self, url):
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != 'https' or parsed.netloc != 'cloud-api.yandex.net' or parsed.query
                or parsed.fragment or not parsed.path.startswith('/v1/disk/operations/')):
            raise Failure('Invalid Yandex operation URL')
        endpoint = parsed.path[len('/v1/disk'):]
        for _ in range(30):
            status = self.request('GET', endpoint)[1].get('status')
            if status == 'success':
                return
            if status != 'in-progress':
                raise Failure('Yandex operation failed')
            self.http.sleep(2)
        raise Failure('Yandex operation pending; resume later')

    def download(self, item, output):
        if not self.allow_downloads:
            raise Failure('Yandex media access is disabled')
        valid_file(item, self.root)
        if not same_resource(item, self.metadata(item['path'])):
            raise Failure('Yandex source changed before download')
        link = self.request('GET', '/resources/download', {'path': item['path']})[1]
        if link.get('method') != 'GET' or link.get('templated') is not False:
            raise Failure('Invalid Yandex download link')
        hashes = self.http.hashes('Yandex media', trusted_download(link['href']), self.headers,
                                  item['size'], output, media=True)
        if not same_resource(item, self.metadata(item['path'])):
            raise Failure('Yandex source changed during download')
        return hashes


def album_owner(album):
    users = album.get('albumUsers') or []
    return users[0].get('user', {}).get('id') if users else album.get('ownerId')


class Immich:
    def __init__(self, url, key, http):
        self.url, self.http = url, http
        self.headers = {'x-api-key': key, 'Accept': 'application/json'}
        self.owner = None

    def call(self, method, endpoint, data=None, *, body=None, headers=None, retry=None):
        allowed = method == 'GET' and endpoint in ('/users/me', '/albums')
        allowed |= method == 'GET' and endpoint.startswith('/albums?')
        allowed |= method == 'GET' and bool(re.fullmatch(r'/assets/[0-9a-f-]{36}(?:/original\?edited=false)?', endpoint))
        allowed |= method == 'GET' and bool(re.fullmatch(r'/albums/[0-9a-f-]{36}', endpoint))
        allowed |= method == 'POST' and endpoint in ('/search/metadata', '/albums', '/assets')
        allowed |= method == 'PUT' and bool(re.fullmatch(r'/albums/[0-9a-f-]{36}/assets', endpoint))
        if not allowed:
            raise Failure('Unsupported Immich operation')
        request_headers = {**self.headers, **(headers or {})}
        if data is not None:
            body = json.dumps(data).encode()
            request_headers['Content-Type'] = 'application/json'
        if retry is None:
            retry = endpoint != '/albums' or method != 'POST'
        return self.http.json('Immich', self.url + endpoint, method, request_headers, body, retry)[1]

    def authenticate(self):
        value = self.call('GET', '/users/me').get('id')
        try:
            self.owner = str(uuid.UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise Failure('Immich did not return a valid account ID') from None
        return self.owner

    def catalog(self):
        # Explicit visibility sweeps include archived, hidden, and locked originals.
        # Partner/shared assets returned by search cannot support a deletion.
        assets = {}
        for visibility in ('timeline', 'archive', 'hidden', 'locked'):
            page, seen = 1, set()
            while True:
                result = self.call('POST', '/search/metadata', {'page': page, 'size': 500,
                    'withExif': True, 'withStacked': True, 'withDeleted': False, 'visibility': visibility})
                result = result.get('assets', {})
                if not isinstance(result.get('items'), list) or 'nextPage' not in result:
                    raise Failure('Unsupported Immich search pagination')
                for asset in result['items']:
                    key = str(uuid.UUID(asset['id']))
                    if key in seen:
                        raise Failure('Immich catalog changed during pagination')
                    seen.add(key)
                    if eligible(asset, self.owner):
                        assets[key] = asset
                next_page = result['nextPage']
                if next_page is None:
                    break
                if str(next_page) != str(page + 1):
                    raise Failure('Invalid Immich next page')
                page += 1
        return list(assets.values())

    def asset(self, asset_id):
        asset_id = str(uuid.UUID(asset_id))
        asset = self.call('GET', '/assets/' + asset_id)
        if asset.get('id') != asset_id or not eligible(asset, self.owner):
            raise Failure('Immich supporting original is unavailable or belongs to another account')
        checksum(asset)
        return asset

    def hashes(self, asset, expected=None):
        # Always request the original, never an edited version or preview.
        value = self.http.hashes('Immich original', self.url + '/assets/' + str(uuid.UUID(asset['id']))
                                 + '/original?edited=false', self.headers, expected)
        if value['sha1'] != checksum(asset):
            raise Failure('Immich stored checksum differs from its original')
        if asset_identity(self.asset(asset['id'])) != asset_identity(asset):
            raise Failure('Immich asset changed during hashing')
        return value

    def album(self, name, saved_id=None):
        query = urllib.parse.urlencode({'isOwned': 'true', 'name': name})
        albums = [a for a in self.call('GET', '/albums?' + query)
                  if a.get('albumName') == name and album_owner(a) == self.owner]
        if len(albums) > 1:
            raise Failure('More than one owned destination album has this name')
        if saved_id and (not albums or albums[0]['id'] != saved_id):
            raise Failure('Saved destination album changed or became unavailable')
        value = albums[0] if albums else self.call('POST', '/albums', {'albumName': name})
        if value.get('albumName') != name or album_owner(value) != self.owner:
            raise Failure('Destination album ownership mismatch')
        return str(uuid.UUID(value['id']))

    def add_to_album(self, album_id, asset_id):
        album_id, asset_id = str(uuid.UUID(album_id)), str(uuid.UUID(asset_id))
        self.call('PUT', f'/albums/{album_id}/assets', {'ids': [asset_id]})
        albums = self.call('GET', '/albums?assetId=' + asset_id)
        if not any(a['id'] == album_id and album_owner(a) == self.owner for a in albums):
            raise Failure('Destination album membership verification failed')

    def upload(self, item, source, hashes, state):
        # Multipart body is spooled privately; media never needs to fit in RAM.
        boundary = uuid.uuid4().hex
        suffix = re.sub('[^A-Za-z0-9.]', '', '.' + item['name'].rsplit('.', 1)[-1])
        with tempfile.TemporaryFile(dir=state) as payload:
            for key, value in {'fileCreatedAt': item['created'], 'fileModifiedAt': item['modified'],
                               'filename': item['name']}.items():
                if key != 'filename':
                    try:
                        dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
                    except (ValueError, TypeError, AttributeError):
                        raise Failure('Missing or invalid source timestamp') from None
                payload.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
            mime = mimetypes.guess_type(item['name'])[0] or 'application/octet-stream'
            payload.write(f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; filename="original{suffix}"\r\nContent-Type: {mime}\r\n\r\n'.encode())
            source.seek(0)
            shutil.copyfileobj(source, payload, 1024 * 1024)
            payload.write(f'\r\n--{boundary}--\r\n'.encode())
            length = payload.tell()
            payload.seek(0)
            response = self.call('POST', '/assets', body=payload, headers={
                'Content-Type': 'multipart/form-data; boundary=' + boundary,
                'Content-Length': str(length), 'x-immich-checksum': hashes['sha1']})
            return str(uuid.UUID(response['id']))
