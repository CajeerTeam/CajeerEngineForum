#!/usr/bin/env python3
"""Fetch an existing published Forum distribution; never build or sign a baseline."""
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
    require(re.fullmatch('[a-f0-9]{40}', commit), 'Invalid tag commit')
    metadata = json.loads(command(root, 'git', 'show', commit + ':release.json'))
    upstream = command(root, 'git', 'show', commit + ':VERSION')
    require(metadata.get('edition') == 'forum' and metadata.get('edition_version') == version
            and metadata.get('version') == metadata.get('upstream_version') == upstream
            and metadata.get('channel') == 'stable', 'Historical tag identity mismatch')
    return commit, metadata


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
    require(re.fullmatch('[a-f0-9]{40}', commit), 'Invalid historical commit')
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


def fetch(root, directory, key, version):
    commit, metadata = historic_identity(root, version)
    require(key.is_file() and not key.is_symlink() and key.stat().st_size <= 4096,
            'Independent trusted publisher key required')
    require(len(base64.b64decode(key.read_text().strip(), validate=True)) == 32, 'Invalid publisher key')
    try:
        release = json.loads(command(root, 'gh', 'api', f'repos/{REPO}/releases/tags/v{version}'))
        remote_commit = json.loads(command(root, 'gh', 'api', f'repos/{REPO}/commits/v{version}'))['sha']
    except subprocess.CalledProcessError as exc:
        raise ValueError('Published historical release v' + version + ' unavailable; restore its original signed assets') from exc
    require(remote_commit == commit, 'Remote and checked-out historical tag differ')
    assets = release_assets(release, version, commit)
    # A failed download or verification must not leave a usable baseline directory.
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        args = ['gh', 'release', 'download', 'v' + version, '--repo', REPO, '--dir', str(directory)]
        for name in sorted(assets):
            args += ['--pattern', name]
        subprocess.run(args, cwd=root, check=True, timeout=300)
        sha = verify_local(root, directory, key, version, metadata, assets)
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
    args = parser.parse_args()
    try:
        result = fetch(ROOT, args.directory.absolute(), args.trusted_key.absolute(), args.version)
        print(json.dumps(result, sort_keys=True))
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print('Historical baseline rejected: ' + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
