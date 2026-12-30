# Yandex Disk to Immich cleanup

Find exact copies of Yandex Disk files in your Immich account, import unique
photos and videos into an album, then remove verified Yandex copies.

The tool uses only REST APIs. No database access, server shell, Kubernetes,
Yandex synchronization client, or administrator account is required. The Immich
API key determines the account: other users' and partners' assets cannot justify
deletion.

## Install

Requires Python 3.11 or newer on Linux/macOS, HTTPS access to Immich, and enough
temporary disk space for approximately twice the largest file being imported.
There are no third-party runtime dependencies. The REST integration targets
Immich 3.4.x; other versions have not been verified. Tests use synthetic offline
API fixtures, not a live service compatibility matrix.

```bash
git clone https://github.com/ermolaevp/yandex-disk-to-immich-cleanup.git
cd yandex-disk-to-immich-cleanup
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

## Configure

```bash
yandex-immich setup \
  --immich-url https://photos.example.test \
  --yandex-folder 'disk:/Camera' \
  --immich-album 'Imported from Yandex'
```

Keys are entered using hidden prompts. They are never accepted as command-line
arguments or printed. Setup writes an owned mode-0600
`.private/yandex-immich/config.json` inside a mode-0700 directory. This directory
is ignored by Git. The server URL is a configuration parameter; there is no
built-in Immich host or account ID.

| Parameter | Meaning |
| --- | --- |
| `immich_url` | Canonical HTTPS server URL; `/api` is added if absent. Reverse-proxy path prefixes are supported. |
| `immich_key` | API key for the account containing or receiving originals. |
| `yandex_token` | Yandex OAuth token with Disk read/write access. |
| `yandex_folder` | Recursive source, such as `disk:/Camera` or `/Camera`. The Disk root is rejected. |
| `immich_album` | Exact name of an owned destination album for unique media. Created by `import` if absent. |

All five values are configuration fields. For unattended setup, copy
[`config.example.json`](config.example.json) into the private directory, replace
the placeholders, and set directory mode `0700` and file mode `0600`. Existing
configuration can be edited in place. A different server, account, folder, or
album requires a new state directory; tokens may be rotated for the same accounts.

Choose a separate private job directory with `--state-dir PATH` **before** the
subcommand. Use that same directory for every command in the job:

```bash
yandex-immich --state-dir .private/another-job setup
```

### API permissions

Immich: `user.read`, `asset.read`, `asset.download`; additionally `asset.upload`,
`album.read`, `album.create`, and `albumAsset.create` for import. The key must be
able to read the account's originals, including locked assets. Authentication or
authorization failures stop the workflow; inaccessible locked assets are never
silently treated as absent.

Yandex: create an application following the
[OAuth quickstart](https://yandex.ru/dev/yandex-360/disk/rest/ru/concepts/quickstart),
with `cloud_api:disk.read` and `cloud_api:disk.write`. Authorize the owning Disk
account and provide the resulting OAuth token at the hidden prompt. Yandex scopes
are account-wide; this tool enforces the configured folder boundary locally.
An account over its storage quota may receive
`DiskAPIDisabledForOverdraftUserError`; restore account API access before retrying.

## Run

```bash
# Read-only: enumerate all nested Yandex metadata and compare exact contents.
yandex-immich inventory
yandex-immich compare
yandex-immich status

# Optional: download unmatched photos/videos, upload and verify exact originals,
# and add them to the destination album. Yandex sources remain in place.
yandex-immich import

# Delete only verified copies from the completed comparison/import job.
yandex-immich apply                 # move individual files to Trash
# OR:
yandex-immich apply --permanently   # bypass Trash; cannot be undone
```

Review `.private/yandex-immich/comparison.json` or `comparison.csv` before apply.
There is no automatic deletion after comparison or import. The album is an Immich
album, not a server filesystem folder. Only unique imports are added to it;
existing matching assets retain their album organization.

Inventory and compare never request Yandex previews, download links, or media
contents. **Comparison streams candidate Immich originals over the network** to
calculate MD5 and SHA-256, because Yandex and Immich expose different checksum
formats. These streams are hashed in memory and not saved. Byte sizes narrow the
candidate set; missing Immich size metadata requires hashing that candidate.
One original is processed at a time.

Import downloads only unmatched supported image/video formats, one at a time.
It checks Yandex metadata before and after the download, size, MD5, and SHA-256
when supplied; uploads unchanged bytes with an SHA-1 deduplication header; then
streams the Immich original back to verify its contents and stored checksum.
Temporary media and multipart payloads are removed when closed. Empty files,
unsupported media, uncertain matches, failed imports, and changing sources remain
on Yandex. Identical filenames are not evidence of identical contents; renamed
copies can match. Recompressed or edited images are retained unless original
bytes match.

## Deletion and recovery

Apply consumes the same frozen comparison plus successfully verified imports.
It immediately rechecks account ownership, original availability, hashes, and
Yandex identity before deleting each individual file, with Yandex's MD5 guard.
It never deletes folders, Immich assets, or unrelated Trash. A complete Yandex
rescan records confirmed removals and remaining files afterward.

The default pause is three seconds between pending files (`apply --delay 3`).
HTTP 401 recovery waits ten seconds, allows five retries, and resets after a
successful operation. HTTP 403 stops. Transient errors have bounded retries.
Deletion requests are never blindly retried: the next attempt reconciles fresh
metadata and repeats original verification. Asynchronous operations are journaled
and polled. Re-running the **same command** resumes an interrupted job; upload
retries use Immich's owner-scoped checksum deduplication.

Keep the frozen `comparison.json`, `imports.json`, and `deletions.jsonl` together
while resuming. Run `import` and `apply` against that same comparison rather than
re-running compare between stages. Start a new state directory for a new job.
Keep both libraries stable during a job: neither service provides a cross-service
transactional snapshot. A manifest hash detects accidental edits; it is not a
signature against someone who can modify your private state.

Reports, inventories, caches, and the deletion journal contain personal metadata.
They stay under the ignored private directory, with no telemetry and no raw
request/response logging. `status` reads local counts without contacting either
service. When the job is finished, remove its private state directory to remove
the local credentials and metadata. Filesystem removal does not guarantee secure
erasure from backups or SSD storage.

## Development

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
python tools/check_public_tree.py
```

Tests cover pagination and Unicode paths, account/folder boundaries, hash
evidence, missing/changed/offline originals, upload/deletion resumption, guarded
deletion, auth retry limits, redirect credential boundaries, and a complete
synthetic inventory → compare → import → apply workflow. They require no keys.

API references: [Yandex metadata](https://yandex.ru/dev/yandex-360/disk/rest/ru/reference/meta),
[download](https://yandex.ru/dev/yandex-360/disk/rest/ru/reference/content),
[deletion](https://yandex.ru/dev/yandex-360/disk/rest/ru/reference/delete),
[Immich API source](https://github.com/immich-app/immich/tree/v3.4.2/server/src/controllers).

MIT licensed. This project is not affiliated with Yandex or Immich.
