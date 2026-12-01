#!/usr/bin/env python3
"""Fetch a published Forum dist or verify an original offline backup; never sign a baseline."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parent.parent
REPO = 'CajeerTeam/CajeerEngineForum'


def require(ok, message):
    if not ok:
        raise ValueError(message)


def command(root, *args):
    return subprocess.check_output(args, cwd=root, text=True, timeout=300).strip()


def historic_identity(root, version):
    require(re.fullmatch(r'\d+\.\d+\.\d+', version) is not None, 'Invalid historical version')
    ref = 'refs/tags/v' + version
    try:
        commit = command(root, 'git', 'rev-parse', '--verify', ref + '^{commit}')
        command(root, 'git', 'merge-base', '--is-ancestor', commit, 'HEAD')
    except subprocess.CalledProcessError as exc:
        raise ValueError('Missing or non-ancestor historical tag ' + ref + '; restore the authentic release, never retag current code') from exc
    return commit, commit_identity(root, version, commit)


def commit_identity(root, version, commit):
    require(re.fullmatch(r'\d+\.\d+\.\d+', version) is not None, 'Invalid historical version')
    require(re.fullmatch('[a-f0-9]{40}', commit) is not None, 'Expected full historical commit SHA')
    require(command(root, 'git', 'rev-parse', '--verify', commit + '^{commit}') == commit, 'Historical commit identity mismatch')
    command(root, 'git', 'merge-base', '--is-ancestor', commit, 'HEAD')
    metadata = json.loads(command(root, 'git', 'show', commit + ':release.json'))
    upstream = command(root, 'git', 'show', commit + ':VERSION')
    require(metadata.get('edition') == 'forum' and metadata.get('edition_version') == version
            and metadata.get('version') == metadata.get('upstream_version') == upstream
            and metadata.get('channel') == 'stable', 'Historical tag identity mismatch')
    require(command(root, 'git', 'rev-parse', 'HEAD') != commit, 'Historical commit must precede HEAD')
    return metadata


def digest(path):
    require(path.is_file() and not path.is_symlink(), 'Missing regular historical asset: ' + path.name)
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def release_assets(release, version, commit):
    require(release.get('tag_name') == 'v' + version and release.get('draft') is False
            and release.get('prerelease') is False and bool(release.get('published_at')),
            'Historical release must be a published stable release')
    name = f'cajeerengine-{version}-dist.zip'
    expected = {name, name + '.sig', name + '.sha256'}
    assets = {}
    for asset in release.get('assets', []):
        if asset.get('name') in expected:
            require(asset['name'] not in assets and asset.get('state') == 'uploaded'
                    and type(asset.get('id')) is int and asset['id'] > 0
                    and type(asset.get('size')) is int and asset['size'] > 0,
                    'Invalid or duplicate historical asset')
            assets[asset['name']] = {k: asset.get(k) for k in ('id', 'name', 'state', 'size', 'digest')}
    require(set(assets) == expected, 'Historical release lacks its exact dist, signature or SHA256 sidecar')
    require(commit is None or re.fullmatch('[a-f0-9]{40}', commit), 'Invalid historical commit')
    return assets


def verify_local(root, directory, key, version, metadata, assets):
    name = f'cajeerengine-{version}-dist.zip'
    require(set(p.name for p in directory.iterdir()) == set(assets), 'Unexpected historical download inventory')
    for asset_name, asset in assets.items():
        path = directory / asset_name
        sha = digest(path)
        require(path.stat().st_size == asset['size'], 'Historical asset size changed: ' + asset_name)
        if asset.get('digest') is not None:
            require(asset['digest'] == 'sha256:' + sha, 'Historical asset digest changed: ' + asset_name)
    package = directory / name
    sha = digest(package)
    require((directory / (name + '.sha256')).stat().st_size <= 1024
            and (directory / (name + '.sha256')).read_text().strip() == sha + '  ' + name,
            'Historical SHA256 sidecar mismatch')
    # The independent current verifier checks the actual ZIP inventory and signature,
    # including the signed, time-limited authorization for >=1.5.10.
    verified = json.loads(command(root, 'php', str(ROOT / 'deploy/verify.php'), str(package), str(key), sha, version))
    require(verified == {'edition': 'forum', 'edition_version': version,
                        'upstream_version': metadata['upstream_version'], 'sha256': sha},
            'Historical verifier identity mismatch')
    with zipfile.ZipFile(package) as archive:
        require(json.loads(archive.read('cajeerengine/release.json')) == metadata,
                'Signed historical release metadata differs from tagged source')
    return sha


def validate_key(key):
    require(key.is_file() and not key.is_symlink() and key.stat().st_size <= 4096,
            'Independent trusted publisher key required (FORUM_RELEASE_TRUSTED_PUBLIC_KEY_B64)')
    try:
        raw = base64.b64decode(key.read_text().strip(), validate=True)
    except (ValueError, UnicodeError) as exc:
        raise ValueError('Invalid publisher key (expected base64 Ed25519 public key)') from exc
    require(len(raw) == 32, 'Invalid or missing publisher key (FORUM_RELEASE_TRUSTED_PUBLIC_KEY_B64)')


def preflight(root, key, version):
    """Report independently missing inputs together, before attempting any download."""
    require(re.fullmatch(r'\d+\.\d+\.\d+', version) is not None, 'Invalid historical version')
    errors = []
    commit = metadata = release = assets = None
    try:
        commit, metadata = historic_identity(root, version)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        errors.append(str(exc))
    try:
        validate_key(key)
    except (ValueError, OSError) as exc:
        errors.append(str(exc))
    try:
        release = json.loads(command(root, 'gh', 'api', f'repos/{REPO}/releases/tags/v{version}'))
    except (ValueError, OSError, subprocess.SubprocessError):
        errors.append('Published historical release v' + version + ' unavailable; check GitHub access and restore original signed assets')
    if release is not None:
        try:
            # Validate the asset inventory even if local history is missing.
            assets = release_assets(release, version, commit)
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(str(exc))
    if commit is not None and release is not None:
        try:
            remote_commit = json.loads(command(root, 'gh', 'api', f'repos/{REPO}/commits/v{version}'))['sha']
            require(remote_commit == commit, 'Remote and checked-out historical tag differ')
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
    require(not errors, '; '.join(errors))
    return commit, metadata, release, assets


def verify_backup(root, directory, key, version, commit):
    """Read-only validation of original bytes before restoring a missing tag/release.

    The operator supplies a separately authenticated historical commit and key.
    A successful result is not proof of previous publication or runtime acceptance.
    """
    metadata = commit_identity(root, version, commit)
    # A missing ref is expected during restoration. An existing conflicting ref
    # must not be silently treated as the intended history.
    tag = subprocess.run(['git', 'show-ref', '--verify', '--quiet', 'refs/tags/v' + version], cwd=root, timeout=30)
    require(tag.returncode in (0, 1), 'Cannot inspect local historical tag')
    if tag.returncode == 0:
        require(historic_identity(root, version)[0] == commit, 'Existing historical tag differs from approved commit')
    validate_key(key)
    require(directory.is_dir() and not directory.is_symlink(), 'Original backup directory required')
    name = f'cajeerengine-{version}-dist.zip'
    expected = {name, name + '.sig', name + '.sha256'}
    require(set(p.name for p in directory.iterdir()) == expected, 'Original backup must contain exactly dist, signature and SHA256 sidecar')
    # The local inventory is not GitHub evidence: only the independently trusted
    # signature, signed authorization, SHA256 sidecar and commit metadata admit it.
    assets = {n: {'size': (directory/n).stat().st_size, 'digest': 'sha256:' + digest(directory/n)} for n in expected}
    sha = verify_local(root, directory, key, version, metadata, assets)
    return {'version': version, 'commit': commit, 'sha256': sha, 'scope': 'offline-backup-only',
            'published': False, 'runtime_verified': False}


def read_expected_receipt(path, version):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 4096,
            'Expected regular candidate admission receipt')
    receipt = json.loads(path.read_text())
    require(isinstance(receipt, dict) and set(receipt) == {'version', 'commit', 'sha256'}
            and receipt['version'] == version
            and isinstance(receipt['commit'], str) and re.fullmatch(r'[a-f0-9]{40}', receipt['commit'])
            and isinstance(receipt['sha256'], str) and re.fullmatch(r'[a-f0-9]{64}', receipt['sha256']),
            'Invalid candidate admission receipt')
    return receipt


def fetch(root, directory, key, version, expected_receipt=None):
    expected = read_expected_receipt(expected_receipt, version) if expected_receipt is not None else None
    commit, metadata, release, assets = preflight(root, key, version)
    if expected is not None:
        require(commit == expected['commit'], 'Historical commit differs from candidate admission')
    # A failed download or verification must not leave a usable baseline directory.
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        args = ['gh', 'release', 'download', 'v' + version, '--repo', REPO, '--dir', str(directory)]
        for name in sorted(assets):
            args += ['--pattern', name]
        subprocess.run(args, cwd=root, check=True, timeout=300)
        sha = verify_local(root, directory, key, version, metadata, assets)
        if expected is not None:
            require(sha == expected['sha256'], 'Historical dist differs from candidate admission')
        # Detect a tag move or asset replacement while fetching.
        after = json.loads(command(root, 'gh', 'api', f'repos/{REPO}/releases/tags/v{version}'))
        require(release_assets(after, version, commit) == assets and after.get('id') == release.get('id'),
                'Historical release assets changed during verification')
        require(json.loads(command(root, 'gh', 'api', f'repos/{REPO}/commits/v{version}'))['sha'] == commit,
                'Historical tag changed during verification')
    except BaseException:
        shutil.rmtree(directory)
        raise
    return {'version': version, 'commit': commit, 'sha256': sha}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', required=True)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--trusted-key', type=Path, required=True)
    parser.add_argument('--verify-backup-commit', metavar='SHA', help='Read-only offline validation against a separately authenticated full commit SHA; does not publish or certify runtime')
    parser.add_argument('--expected-receipt', type=Path, help='Require the same verified commit and dist SHA256 as candidate admission; online only')
    args = parser.parse_args()
    if args.verify_backup_commit and args.expected_receipt:
        parser.error('--expected-receipt cannot be used for offline backup verification')
    try:
        if args.verify_backup_commit:
            result = verify_backup(ROOT, args.directory.absolute(), args.trusted_key.absolute(), args.version, args.verify_backup_commit)
        else:
            result = fetch(ROOT, args.directory.absolute(), args.trusted_key.absolute(), args.version, args.expected_receipt)
        print(json.dumps(result, sort_keys=True))
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print('Historical baseline rejected: ' + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
