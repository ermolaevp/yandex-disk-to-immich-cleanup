"""Operator CLI; setup uses hidden prompts, never secret command arguments."""
import argparse
import getpass
import json
import os
from pathlib import Path
import sys
import urllib.parse

from . import __version__
from .clients import HTTP, Immich, Yandex
from .common import Failure, load, locked, private_dir, save, validate_config
from .workflow import Workflow


def parser():
    result = argparse.ArgumentParser(description='Verify Yandex copies against Immich originals and import unique media.')
    result.add_argument('--version', action='version', version=__version__)
    result.add_argument('--state-dir', type=Path, default=Path('.private/yandex-immich'),
                        help='Private state directory (default: .private/yandex-immich)')
    commands = result.add_subparsers(dest='command', required=True)
    setup = commands.add_parser('setup', help='Create private configuration with hidden key prompts')
    setup.add_argument('--immich-url', help='Canonical Immich URL, with or without /api; HTTPS by default')
    setup.add_argument('--allow-http-immich', action='store_true',
                       help='Allow plaintext HTTP to a trusted internal Immich API; the key is sent without TLS')
    setup.add_argument('--yandex-folder', help='Source folder, for example disk:/Camera')
    setup.add_argument('--immich-album', help='Owned destination album for unique photos and videos')
    commands.add_parser('inventory', help='Recursively enumerate Yandex metadata only')
    commands.add_parser('compare', help='Stream candidate Immich originals and write reports; no deletion')
    commands.add_parser('import', help='Download unmatched media, upload exact originals, verify, and add to album')
    apply = commands.add_parser('apply', help='Delete only frozen verified copies; Trash by default')
    apply.add_argument('--permanently', action='store_true', help='Bypass Trash using guarded permanent deletion')
    apply.add_argument('--delay', type=float, default=3, help='Seconds between pending files (default: 3)')
    commands.add_parser('status', help='Show local counts without contacting either service')
    return result


def execute(args):
    os.umask(0o077)
    state = private_dir(args.state_dir)
    with locked(state):
        path = state / 'config.json'
        if args.command == 'setup':
            if path.exists():
                raise Failure('Configuration already exists; edit its private config.json or use a new state directory')
            config = {'immich_url': args.immich_url or input('Immich server URL: ').strip(),
                      'allow_http_immich': args.allow_http_immich,
                      'yandex_folder': args.yandex_folder or input('Yandex source folder (disk:/Camera): ').strip(),
                      'immich_album': args.immich_album or input('Immich destination album: ').strip(),
                      'immich_key': getpass.getpass('Immich API key (hidden): ').strip(),
                      'yandex_token': getpass.getpass('Yandex OAuth token (hidden): ').strip()}
            save(path, validate_config(config))
            print('Configuration saved privately. Run inventory, then compare.')
            return
        if args.command == 'status':
            summary = {}
            for name in ('inventory.json', 'comparison.json', 'imports.json', 'apply-results.json'):
                file = state / name
                if not file.exists():
                    continue
                value = load(file)
                if name == 'inventory.json':
                    summary['inventory_files'] = len(value['files'])
                elif name == 'comparison.json':
                    summary['comparison'] = value['summary']
                elif name == 'imports.json':
                    statuses = {}
                    for row in value['files'].values():
                        statuses[row['status']] = statuses.get(row['status'], 0) + 1
                    summary['imports'] = statuses
                else:
                    summary['cleanup'] = {k: v for k, v in value['summary'].items() if k != 'reappeared'}
            print(json.dumps(summary, indent=2))
            return
        if args.command == 'apply' and not 0 <= args.delay <= 60:
            raise Failure('Delay must be between 0 and 60 seconds')
        config = validate_config(load(path))
        http = HTTP()
        yandex = Yandex(config['yandex_token'], config['yandex_folder'], http, allow_downloads=args.command == 'import')
        # Local HTTP must not send the key or originals through an environment proxy.
        immich_http = HTTP(use_env_proxy=False) if urllib.parse.urlsplit(config['immich_url']).scheme == 'http' else http
        immich = Immich(config['immich_url'], config['immich_key'], immich_http)
        workflow = Workflow(config, state, yandex, immich, progress=lambda text: print(text, flush=True))
        workflow.authenticate()
        if args.command == 'inventory':
            summary = workflow.inventory()
        elif args.command == 'compare':
            summary = workflow.compare()
        elif args.command == 'import':
            summary = workflow.import_unique()
        else:
            summary = workflow.apply(permanent=args.permanently, delay=args.delay)
        print(json.dumps(summary, indent=2))


def main(argv=None):
    try:
        execute(parser().parse_args(argv))
    except KeyboardInterrupt:
        print('Interrupted. Private state retained; rerun the same command to resume.', file=sys.stderr)
        raise SystemExit(130)
    except (Failure, OSError, ValueError, KeyError, TypeError) as error:
        # Never print arbitrary exception bodies: they may contain signed URLs,
        # remote responses, user paths, or credentials. Failure messages are local.
        message = str(error) if isinstance(error, Failure) else 'Local state or response error (' + type(error).__name__ + ')'
        print(message, file=sys.stderr)
        raise SystemExit(1)
