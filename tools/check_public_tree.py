#!/usr/bin/env python3
"""Check release inputs, never read or print runtime private files."""
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
IGNORED = {'.git', '__pycache__', '.venv', 'build', 'dist', '.pytest_cache'}
BAD_SUFFIXES = {'.log', '.har', '.pem', '.key', '.jpg', '.jpeg', '.png', '.mp4', '.mov', '.pyc'}


def check():
    # Git's index is the release boundary. Before git init, inspect source files.
    if (ROOT / '.git').exists():
        output = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, check=True, capture_output=True).stdout
        paths = [ROOT / p.decode() for p in output.split(b'\0') if p]
    else:
        paths = [p for p in ROOT.rglob('*') if p.is_file()
                 and not any(part in IGNORED or part.endswith('.egg-info') for part in p.relative_to(ROOT).parts)]
    failures = 0
    for path in paths:
        parts = path.relative_to(ROOT).parts
        blocked = ('.private' in parts or path.suffix.lower() in BAD_SUFFIXES or path.is_symlink()
                   or path.name in ('config.json', '.env', 'token', 'token-device', 'immich-token', 'kubeconfig'))
        if blocked:
            failures += 1
            continue
        text = path.read_text()
        if re.search(r'-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----|\by0_[A-Za-z0-9_-]{30,}', text):
            failures += 1
    if failures:
        print(f'Public tree rejected: {failures} private/sensitive release input(s).', file=sys.stderr)
        return 1
    print(f'Public tree checked: {len(paths)} source files; no runtime state or recognized key material.')
    return 0


if __name__ == '__main__':
    raise SystemExit(check())
