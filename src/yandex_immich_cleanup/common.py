"""Private state, canonical manifests, and exact-content checks."""
import base64
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import urllib.parse


class Failure(RuntimeError):
    """Safe, operator-facing error without credentials or remote bodies."""


class RemoteError(Failure):
    def __init__(self, service, status):
        self.status = status
        super().__init__(f'{service}: HTTP {status}')


class AuthError(RemoteError):
    pass


class TransportError(Failure):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def seal(value):
    value = {k: v for k, v in value.items() if k != 'manifest_id'}
    return {**value, 'manifest_id': digest(value)}


def unseal(value, kind):
    if (value.get('schema') != 1 or value.get('kind') != kind or value.get('complete') is not True
            or value.get('manifest_id') != digest({k: v for k, v in value.items() if k != 'manifest_id'})):
        raise Failure('A valid completed ' + kind + ' manifest is required')
    return value


def private_dir(path):
    path = Path(path)
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    meta = path.lstat()
    if not stat.S_ISDIR(meta.st_mode) or stat.S_IMODE(meta.st_mode) != 0o700 or meta.st_uid != os.getuid():
        raise Failure('State directory must be owned, not a symlink, and mode 0700')
    return path


def save(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or stat.S_IMODE(meta.st_mode) != 0o600 or meta.st_uid != os.getuid():
            raise Failure('State and credential files must be owned regular files with mode 0600')
        return json.load(stream)


@contextlib.contextmanager
def locked(path):
    fd = os.open(Path(path) / 'lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure('Another command is using this state directory') from None
        yield


def folder(value):
    if not isinstance(value, str):
        raise Failure('A Yandex folder is required')
    if value.startswith('/'):
        value = 'disk:' + value
    # Reject normalization instead of silently expanding the deletion boundary.
    tail = value[len('disk:'):] if value.startswith('disk:/') else ''
    if (not tail or tail == '/' or str(PurePosixPath(tail)) != tail
            or any(p in ('.', '..') for p in tail.split('/'))
            or any(ord(ch) < 32 for ch in value)):
        raise Failure('Use a canonical non-root Yandex folder, for example disk:/Camera')
    return value


def scoped(path, root, allow_root=False):
    folder(root)
    if not isinstance(path, str) or not (path.startswith(root + '/') or (allow_root and path == root)):
        raise Failure('Yandex path is outside the configured folder')
    if folder(path) != path:
        raise Failure('Noncanonical Yandex path')
    return path


IDENTITY = ('path', 'type', 'size', 'created', 'modified', 'md5', 'sha256', 'resource_id')


def same_resource(before, after):
    return isinstance(after, dict) and all(before.get(k) == after.get(k) for k in IDENTITY)


def valid_file(item, root):
    scoped(item.get('path'), root)
    if item.get('type') != 'file' or type(item.get('size')) is not int or item['size'] < 0:
        raise Failure('Invalid file type or size')
    if item.get('name') != PurePosixPath(item['path']).name:
        raise Failure('Filename differs from its resource path')
    if not re.fullmatch('[a-fA-F0-9]{32}', item.get('md5') or ''):
        raise Failure('Missing MD5: file must remain on Yandex')
    if item.get('sha256') and not re.fullmatch('[a-fA-F0-9]{64}', item['sha256']):
        raise Failure('Invalid SHA-256')


def checksum(asset):
    value = asset.get('checksum') or ''
    if re.fullmatch('[a-fA-F0-9]{40}', value):
        return value.lower()
    try:
        decoded = base64.b64decode(value, validate=True)
        if len(decoded) == 20:
            return decoded.hex()
    except (ValueError, TypeError):
        pass
    raise Failure('Missing or unsupported Immich original checksum')


def eligible(asset, owner):
    return (asset.get('ownerId') == owner and asset.get('isTrashed') is False
            and asset.get('isOffline') is False and asset.get('hasMetadata') is True)


def asset_identity(asset):
    return {k: asset.get(k) for k in ('id', 'ownerId', 'checksum', 'updatedAt', 'isTrashed', 'isOffline', 'hasMetadata')}


def content_matches(item, hashes):
    return (hashes.get('size') == item.get('size') and hashes.get('md5') == (item.get('md5') or '').lower()
            and (not item.get('sha256') or hashes.get('sha256') == item['sha256'].lower()))


def stream_hash(response, expected=None, output=None):
    hashes = {name: hashlib.new(name) for name in ('md5', 'sha1', 'sha256')}
    size = 0
    while chunk := response.read(1024 * 1024):
        size += len(chunk)
        if expected is not None and size > expected:
            raise Failure('Original exceeds expected size')
        if output is not None:
            output.write(chunk)
        for value in hashes.values():
            value.update(chunk)
    if expected is not None and size != expected:
        raise Failure('Original size mismatch')
    return {'size': size, **{name: value.hexdigest() for name, value in hashes.items()}}


def immich_url(value, *, allow_http=False):
    if type(allow_http) is not bool:
        raise Failure('allow_http_immich must be a boolean')
    try:
        if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError()
        parsed = urllib.parse.urlsplit(value)
        schemes = ('https', 'http') if allow_http else ('https',)
        if (parsed.scheme not in schemes or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or '?' in value or '#' in value
                or parsed.port == 0 or parsed.netloc.endswith(':')):
            raise ValueError()
    except ValueError:
        detail = 'HTTPS or explicitly enabled HTTP' if allow_http else 'HTTPS (local HTTP requires allow_http_immich=true)'
        raise Failure('Immich URL must use ' + detail + ' without embedded credentials, whitespace, query, or fragment') from None
    value = value.rstrip('/')
    return value if value.endswith('/api') else value + '/api'


def validate_config(config):
    for key in ('immich_key', 'yandex_token'):
        token = config.get(key)
        if not isinstance(token, str) or not token or len(token) > 8192 or any(c.isspace() for c in token):
            raise Failure('Missing or invalid ' + key)
    config['allow_http_immich'] = config.get('allow_http_immich', False)
    config['immich_url'] = immich_url(config.get('immich_url', ''), allow_http=config['allow_http_immich'])
    config['yandex_folder'] = folder(config.get('yandex_folder'))
    album = config.get('immich_album')
    if not isinstance(album, str) or not album.strip() or any(ord(c) < 32 for c in album):
        raise Failure('An Immich album name is required')
    return config
