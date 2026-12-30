#!/usr/bin/env python3
"""Exercise Docker context filtering and non-root private-state mounts offline."""
import argparse
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]


def docker(*args, **kwargs):
    return subprocess.check_output(['docker', *args], **kwargs)


def check_context():
    with tempfile.TemporaryDirectory(prefix='yandex-immich-context-') as directory:
        context = Path(directory)
        for name in ('Dockerfile', '.dockerignore', 'pyproject.toml', 'README.md', 'LICENSE'):
            shutil.copyfile(ROOT / name, context / name)
        shutil.copytree(ROOT / 'src', context / 'src', ignore=shutil.ignore_patterns('__pycache__', '*.egg-info'))
        marker = b'SYNTHETIC_PRIVATE_CONTEXT_CANARY'
        for name in ('.private/config.json', '.env', 'config.json', 'trace.log', 'trace.har', 'photo.jpg',
                     'src/yandex_immich_cleanup/credentials.json', 'src/yandex_immich_cleanup/private.mp4'):
            path = context / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(marker)
        image = 'yandex-immich-context:' + uuid.uuid4().hex
        container = None
        try:
            # COPY the effective context so the test exercises Docker's actual
            # ignore semantics, rather than approximating them with glob rules.
            docker('build', '-q', '-t', image, '-f', '-', str(context),
                   input=b'FROM scratch\nCOPY . /context/\n')
            container = docker('create', image, '/unused').decode().strip()
            with tarfile.open(fileobj=io.BytesIO(docker('export', container))) as archive:
                for entry in archive:
                    if entry.isfile():
                        assert marker not in archive.extractfile(entry).read(), 'Private canary entered Docker context: ' + entry.name
        finally:
            if container:
                docker('rm', container)
            docker('image', 'rm', image)


def check_runtime(image):
    with tempfile.TemporaryDirectory(prefix='yandex-immich-state-') as directory:
        state = Path(directory)
        state.chmod(0o700)
        uid, gid = os.getuid(), os.getgid()
        # CI and developer shells normally supply a non-root UID. Even when the
        # checker runs as root, exercise an unprivileged container identity.
        if uid == 0:
            uid, gid = 10001, 10001
            os.chown(state, uid, gid)
        options = ['run', '--rm', '--network', 'none', '--user', f'{uid}:{gid}',
                   '--mount', f'type=bind,src={state},dst=/state']
        setup = '''from unittest.mock import patch
from yandex_immich_cleanup.cli import execute, parser
with patch('getpass.getpass', side_effect=['synthetic-immich', 'synthetic-yandex']):
    execute(parser().parse_args(['--state-dir','/state','setup','--allow-http-immich',
       '--immich-url','http://immich-server:2283','--yandex-folder','disk:/Camera','--immich-album','Imported']))
'''
        docker(*options, '--entrypoint', 'python', image, '-c', setup)
        path = state / 'config.json'
        value = json.loads(path.read_text())
        assert value['allow_http_immich'] is True
        assert value['immich_url'] == 'http://immich-server:2283/api'
        assert path.stat().st_uid == uid and path.stat().st_mode & 0o777 == 0o600
        assert state.stat().st_mode & 0o777 == 0o700
        assert json.loads(docker(*options, image, 'status')) == {}
        assert b'--allow-http-immich' in docker(*options, image, 'setup', '--help')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Previously built tool image')
    args = parser.parse_args()
    check_context()
    check_runtime(args.image)
    print('Docker context canaries excluded; container setup/status and private UID/GID permissions verified.')
