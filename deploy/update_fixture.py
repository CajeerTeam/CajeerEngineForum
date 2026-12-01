#!/usr/bin/env python3
"""Build metadata for an isolated, synthetic SQL-migration test target.

Only mutate a freshly extracted disposable distribution. Never edit the original
ZIP, a real release, or its signed manifest; the release builder creates a new
manifest and the test operator signs the new ZIP independently.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

ASSETS = ('index.html', 'assets/admin-app.js', 'assets/admin-app.css',
          'assets/admin-preview.js', 'assets/admin-preview.css')


def version_tuple(version):
    match = re.fullmatch(r'(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-rc\.([1-9]\d*))?', version)
    if not match:
        raise ValueError('Expected stable or RC semantic version')
    major, minor, patch = map(int, match.groups()[:3])
    rc = match.group(4)
    return major, minor, patch, rc is None, int(rc or 0)


def next_patch(version):
    major, minor, patch, stable, _ = version_tuple(version)
    return f'{major}.{minor}.{patch+int(stable)}'


def check_admin(root):
    code = (r'require $argv[1]."/core/Admin/AdminAssetPublisher.php"; '
            r'exit((new CajeerEngine\Admin\AdminAssetPublisher($argv[1]))->manifest()["ready"]?0:1);')
    subprocess.run(['php', '-r', code, str(root)], check=True, timeout=30)


def prepare(root, version, minimum):
    root = Path(root).resolve()
    if (root / '.env').exists() or (root / 'storage/app/installed.lock').exists():
        raise ValueError('Expected an uninstalled disposable dist tree')
    if (root / 'admin/static').exists():
        raise ValueError('Expected extracted dist, not a source checkout')
    release_path = root / 'release.json'
    metadata = json.loads(release_path.read_text())
    old = metadata['edition_version']
    if metadata.get('edition') != 'forum' or not version_tuple(minimum) <= version_tuple(old) < version_tuple(version) or not version_tuple(version)[3]:
        raise ValueError('Invalid synthetic upgrade identities')
    check_admin(root)
    public = root / 'public/admin'
    app = public / 'assets/admin-app.js'
    index = public / 'index.html'
    changes = {app: [(f"const FORUM_EDITION = '{old}'", f"const FORUM_EDITION = '{version}'")],
               index: [(f'/admin/assets/admin-app.{ext}?v={old}"', f'/admin/assets/admin-app.{ext}?v={version}"') for ext in ('js', 'css')]}
    updated = {}
    for path, replacements in changes.items():
        body = path.read_bytes()
        for before, after in replacements:
            if body.count(before.encode()) != 1:
                raise ValueError(f'Unexpected edition marker in {path.name}')
            body = body.replace(before.encode(), after.encode())
        updated[path] = body
    changelog = root / 'CHANGELOG.md'
    history = changelog.read_text()
    if re.search(r'^## \[' + re.escape(version) + r'\]', history, re.M):
        raise ValueError('Fixture edition already exists')
    metadata['edition_version'] = version
    metadata['channel'] = 'stable'
    if 'upgrade_compatibility' in metadata:
        metadata['upgrade_compatibility']['min_from'] = minimum
    metadata['stability'] = 'production-qualification-required'
    metadata['product_changes'] = [f'Forum Edition {version}: disposable CI SQL migration fixture; never publish.'] + metadata['product_changes']
    for field in ('source_artifact', 'dist_artifact', 'artifact_index'):
        value = metadata['distribution'][field]
        if value.count(f'cajeerengine-{old}-') != 1:
            raise ValueError('Unexpected artifact identity: ' + field)
        metadata['distribution'][field] = value.replace(f'cajeerengine-{old}-', f'cajeerengine-{version}-')
    for path, body in updated.items():
        path.write_bytes(body)
    manifest_path = public / 'assets/admin-manifest.json'
    manifest = json.loads(manifest_path.read_text())
    for relative in ASSETS:
        body = (public / relative).read_bytes()
        manifest['files'][relative] = {'path': '/admin/' + relative, 'exists': True,
                                      'size': len(body), 'sha256': hashlib.sha256(body).hexdigest()}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    changelog.write_text(f'## [{version}] — Disposable CI migration fixture\n\n- Not a production release.\n\n' + history)
    release_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + '\n')
    check_admin(root)
    return version


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('version')
    parser.add_argument('minimum')
    args = parser.parse_args()
    prepare(args.root, args.version, args.minimum)
