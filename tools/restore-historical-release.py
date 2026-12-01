#!/usr/bin/env python3
"""Verify and optionally restore an ORIGINAL signed release backup, never rebuild it.

No network writes unless --apply is passed. The owner must independently authenticate
both the original backup and historical commit; a version in Git is not publication.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('historical', ROOT / 'tools/fetch-historical-dist.py')
historical = importlib.util.module_from_spec(spec)
spec.loader.exec_module(historical)
REPO = historical.REPO
VERSION = '1.5.11'
TAG = 'v' + VERSION
require = historical.require


def names():
    result = {f'cajeerengine-{VERSION}-artifacts.json'}
    for mode in ('source', 'dist'):
        prefix = f'cajeerengine-{VERSION}-{mode}'
        result.update(prefix + suffix for suffix in ('.zip', '.zip.sig', '.zip.sha256', '.manifest.json'))
    return result


def inventory(directory):
    require(directory.is_dir() and not directory.is_symlink(), 'Original backup directory required')
    require(set(p.name for p in directory.iterdir()) == names(), 'Original backup must contain the complete nine-file source/dist release inventory')
    return {name: historical.digest(directory / name) for name in sorted(names())}


def verify(root, directory, key, commit):
    metadata = historical.commit_identity(root, VERSION, commit)
    historical.validate_key(key)
    hashes = inventory(directory)
    with tempfile.TemporaryDirectory(prefix='forum-historical-verify-') as tmp:
        tmp = Path(tmp)
        # Same independent dist verifier as the publishing admission gate.
        dist = tmp / 'dist'; dist.mkdir()
        for suffix in ('.zip', '.zip.sig', '.zip.sha256'):
            name = f'cajeerengine-{VERSION}-dist{suffix}'
            shutil.copyfile(directory / name, dist / name)
        historical.verify_backup(root, dist, key, VERSION, commit)
        approved = tmp / 'release.json'
        approved.write_text(json.dumps(metadata), encoding='utf-8')
        historical.command(root, 'php', str(ROOT / 'tools/verify-signed-release.php'), str(directory), str(key), str(approved))
        for mode in ('source', 'dist'):
            with zipfile.ZipFile(directory / f'cajeerengine-{VERSION}-{mode}.zip') as archive:
                require(json.loads(archive.read('cajeerengine/release.json')) == metadata,
                        f'Signed {mode} metadata differs from approved historical commit')
    require(inventory(directory) == hashes, 'Backup changed during verification')
    return hashes


def gh(root, *args):
    return historical.command(root, 'gh', *args)


def api(root, endpoint):
    return json.loads(gh(root, 'api', f'repos/{REPO}/{endpoint}'))


def remote_state(root, commit):
    # Enumerate authoritative inventories. An authentication/transport error is
    # never interpreted as an absent tag or release.
    refs = api(root, f'git/matching-refs/tags/{TAG}')
    require(isinstance(refs, list), 'Invalid remote ref inventory')
    ref = [r for r in refs if r.get('ref') == 'refs/tags/' + TAG]
    require(len(ref) <= 1, 'Duplicate historical ref')
    if ref:
        require(api(root, f'commits/{TAG}').get('sha') == commit, 'Remote historical tag points to another commit; refusing to move it')
    pages = json.loads(gh(root, 'api', '--paginate', '--slurp', f'repos/{REPO}/releases?per_page=100'))
    require(isinstance(pages, list) and all(isinstance(p, list) for p in pages), 'Invalid release inventory')
    matches = [r for page in pages for r in page if r.get('tag_name') == TAG]
    require(len(matches) <= 1, 'Duplicate historical releases')
    return bool(ref), matches[0] if matches else None


def verify_remote_files(root, release, hashes):
    assets = release.get('assets', [])
    require(len(assets) == len(hashes) and {a.get('name') for a in assets} == set(hashes), 'Remote release inventory differs; refusing overwrite')
    require(all(a.get('state') == 'uploaded' for a in assets), 'Remote upload incomplete')
    with tempfile.TemporaryDirectory(prefix='forum-historical-download-') as tmp:
        gh(root, 'release', 'download', TAG, '--repo', REPO, '--dir', tmp, '--pattern', '*')
        require(inventory(Path(tmp)) == hashes, 'Remote release bytes differ from original backup')


def release_identity(release):
    # Download counters and updated_at can change when checking the original bytes.
    return (release.get('id'), release.get('tag_name'), release.get('draft'), release.get('prerelease'),
            sorted((a.get('id'), a.get('name'), a.get('state'), a.get('size'), a.get('digest'))
                   for a in release.get('assets', [])))


def restore(root, directory, key, commit, apply=False):
    hashes = verify(root, directory, key, commit)
    receipt = {'version': VERSION, 'commit': commit, 'asset_sha256': hashes,
               'scope': 'original-backup-restoration', 'published': False, 'runtime_verified': False}
    if not apply:
        return receipt  # Offline, no remote access or mutation.
    # Prevent writes from an outdated checkout or a checkout of another repository.
    head = historical.command(root, 'git', 'rev-parse', 'HEAD')
    require(api(root, 'commits/main').get('sha') == head, 'Check out the current repository main before restoration')
    with tempfile.TemporaryDirectory(prefix='forum-historical-upload-') as tmp:
        staged = Path(tmp)
        for name in hashes:
            shutil.copyfile(directory / name, staged / name)
        require(verify(root, staged, key, commit) == hashes, 'Original files changed before upload')
        tagged, release = remote_state(root, commit)
        if release is not None:
            require(tagged, 'Existing release has no matching historical tag')
            require(release.get('prerelease') is False, 'Existing release is a prerelease')
            verify_remote_files(root, release, hashes)
        else:
            if not tagged:
                # Non-forced creation only. GitHub rejects an existing ref.
                gh(root, 'api', '--method', 'POST', f'repos/{REPO}/git/refs', '-f', 'ref=refs/tags/' + TAG, '-f', 'sha=' + commit)
            tagged, existing = remote_state(root, commit)
            require(tagged and existing is None, 'Remote release state changed; stop and inspect')
            gh(root, 'release', 'create', TAG, '--repo', REPO, '--verify-tag', '--draft', '--latest=false',
               '--title', f'CajeerEngineForum {VERSION}', '--notes', 'Restoration of independently authenticated original signed release backup.',
               *(str(staged / name) for name in sorted(hashes)))
            tagged, release = remote_state(root, commit)
            require(tagged and release is not None and release.get('draft') is True and release.get('prerelease') is False,
                    'Expected verified draft; inspect GitHub before proceeding')
            verify_remote_files(root, release, hashes)
        # Fetch the exact ref without force and validate before making a draft public.
        historical.command(root, 'git', 'fetch', 'origin', 'refs/tags/' + TAG + ':refs/tags/' + TAG)
        require(historical.historic_identity(root, VERSION)[0] == commit, 'Fetched historical tag differs from approved commit')
        if release.get('draft') is True:
            # Recheck exact tag/release identity immediately before publication.
            tagged, current = remote_state(root, commit)
            require(tagged and current is not None and release_identity(current) == release_identity(release), 'Draft changed during verification; stop and inspect')
            gh(root, 'release', 'edit', TAG, '--repo', REPO, '--draft=false', '--latest=false')
        tagged, published = remote_state(root, commit)
        require(tagged and published is not None and published.get('draft') is False and published.get('prerelease') is False
                and bool(published.get('published_at')), 'Historical release not confirmed published')
        verify_remote_files(root, published, hashes)
        # Run the same admission path as CI on the newly restored bytes.
        with tempfile.TemporaryDirectory(prefix='forum-historical-admit-') as tmp_admit:
            admitted = historical.fetch(root, Path(tmp_admit) / 'dist', key, VERSION)
            require(admitted['commit'] == commit and admitted['sha256'] == hashes[f'cajeerengine-{VERSION}-dist.zip'],
                    'Restored baseline differs from independently approved backup')
        receipt['published'] = True
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--trusted-key', type=Path, required=True)
    parser.add_argument('--commit', required=True, help='Full SHA independently authenticated as the original release commit')
    parser.add_argument('--apply', action='store_true', help='Restore missing tag and publish original signed assets, not Latest')
    parser.add_argument('--confirm-original-backup', action='store_true', help='Confirm original provenance, not a reconstruction')
    args = parser.parse_args()
    if args.apply and not args.confirm_original_backup:
        parser.error('--apply requires --confirm-original-backup')
    try:
        print(json.dumps(restore(ROOT, args.directory.absolute(), args.trusted_key.absolute(), args.commit, args.apply), indent=2, sort_keys=True))
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print('Historical restoration rejected: ' + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
