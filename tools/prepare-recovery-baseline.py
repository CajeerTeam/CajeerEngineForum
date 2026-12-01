#!/usr/bin/env python3
"""Prepare a NEW, qualification-only 1.5.12 transition tree, never historical 1.5.11.

The immutable source is the tested 1.6.0 commit. No Git refs, signed packages,
credentials or published releases are created by this command.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TESTED_COMMIT = '51f64a812b665b98c657b4bf667b4fcb8d6b45fb'
SOURCE_VERSION = '1.6.0'
RECOVERY_VERSION = '1.5.12'


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.PIPE, text=True, timeout=60).strip()


def replace_exact(path, old, new):
    data = path.read_bytes()
    if data.count(old) != 1:
        raise ValueError(f'Unexpected edition marker in {path.name}')
    path.write_bytes(data.replace(old, new))


def migration_inventory(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted((root / 'migrations').rglob('*.sql'))}


def prepare(root, destination, commit=TESTED_COMMIT):
    root = root.resolve()
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('Refusing to overwrite an existing recovery tree')
    if destination.resolve().is_relative_to(root):
        raise ValueError('Recovery tree must be outside the source checkout')
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('A full immutable Git commit SHA is required')
    if git(root, 'rev-parse', '--verify', commit + '^{commit}') != commit:
        raise ValueError('Source is not the selected commit')
    git(root, 'merge-base', '--is-ancestor', commit, 'HEAD')
    if git(root, 'tag', '--list', 'v' + RECOVERY_VERSION, RECOVERY_VERSION):
        raise ValueError('Recovery version already has a tag; do not reuse its number')
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir(mode=0o700)
    try:
        target = destination / 'target'
        target.mkdir()
        with tempfile.TemporaryFile() as archive:
            subprocess.run(['git', '-C', str(root), 'archive', '--format=tar', commit], stdout=archive, check=True, timeout=120)
            archive.seek(0)
            with tarfile.open(fileobj=archive, mode='r:') as tar:
                for member in tar.getmembers():
                    if not (member.isfile() or member.isdir()):
                        raise ValueError('Unexpected nonregular Git archive entry: ' + member.name)
                tar.extractall(target, filter='data')
        meta = json.loads((target / 'release.json').read_text())
        upstream = (target / 'VERSION').read_text().strip()
        if (meta.get('edition'), meta.get('edition_version'), meta.get('version'), meta.get('upstream_version'), meta.get('channel')) != ('forum', SOURCE_VERSION, upstream, upstream, 'stable'):
            raise ValueError('Unexpected source edition or engine identity')
        if meta.get('upgrade_compatibility', {}).get('min_from') != '1.5.11':
            raise ValueError('Unexpected compatibility floor; review the transition policy')
        inventory = migration_inventory(target)
        if not inventory:
            raise ValueError('Missing source migrations')
        baseline = destination / 'baseline'
        shutil.copytree(target, baseline)
        meta['edition_version'] = RECOVERY_VERSION
        meta['stability'] = 'production-qualification-required'
        for field in ('source_artifact', 'dist_artifact', 'artifact_index'):
            old = meta['distribution'][field]
            if old.count('cajeerengine-' + SOURCE_VERSION + '-') != 1:
                raise ValueError('Unexpected distribution path: ' + field)
            meta['distribution'][field] = old.replace('cajeerengine-' + SOURCE_VERSION + '-', 'cajeerengine-' + RECOVERY_VERSION + '-')
        meta['product_changes'] = [f'Forum Edition {RECOVERY_VERSION}: new recovery transition candidate from tested {SOURCE_VERSION} source {commit}; not a historical release and not production-certified.'] + [s for s in meta['product_changes'] if not s.startswith('Forum Edition ' + SOURCE_VERSION + ':')]
        (baseline / 'release.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\n')
        replace_exact(baseline / 'admin/static/assets/admin-app.js', b"const FORUM_EDITION = '1.6.0'", b"const FORUM_EDITION = '1.5.12'")
        for ext in ('css', 'js'):
            replace_exact(baseline / 'admin/static/index.html', f'/admin/assets/admin-app.{ext}?v=1.6.0"'.encode(), f'/admin/assets/admin-app.{ext}?v=1.5.12"'.encode())
        # The real publisher recomputes all public assets and their manifest.
        subprocess.run(['node', 'admin/scripts/publish-admin-assets.mjs'], cwd=baseline, check=True, timeout=60)
        subprocess.run(['node', 'admin/scripts/publish-admin-assets.mjs', '--check'], cwd=baseline, check=True, timeout=60)
        if migration_inventory(baseline) != inventory:
            raise ValueError('Recovery migration bytes changed')
        notice = ('\n> Qualification-only recovery transition 1.5.12. Derived from tested '
                  f'1.6.0 commit `{commit}`. This is not the original 1.5.11 release, '
                  'not production certification, and not authorized for publication.\n\n')
        readme = baseline / 'README.md'
        readme.write_text(notice + readme.read_text())
        changelog = baseline / 'CHANGELOG.md'
        history = changelog.read_text()
        # The rollback doctor checks the current edition's actual heading, not
        # an informal notice. Preserve the source's release history verbatim.
        if re.search(r'^## \[1\.5\.12\]', history, re.M):
            raise ValueError('Recovery edition already exists in source changelog')
        entry = (f'## [{RECOVERY_VERSION}] — Qualification-only recovery transition\n\n'
                 f'- Derived from immutable source `{commit}` (Forum Edition {SOURCE_VERSION}).\n'
                 '- Migration bytes and upstream engine version are unchanged.\n'
                 '- Not the original 1.5.11 release; not production-certified or authorized for publication.\n\n')
        changelog.write_text(notice + entry + history)
        receipt = {'schema': 1, 'scope': 'recovery-transition-qualification-only',
                   'source_commit': commit, 'source_version': SOURCE_VERSION,
                   'recovery_version': RECOVERY_VERSION, 'upstream_version': upstream,
                   'historical_release': False, 'published': False, 'production_certified': False,
                   'migration_count': len(inventory), 'migration_sha256': inventory}
        (destination / 'recovery-source.json').write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n')
        return receipt
    except BaseException:
        shutil.rmtree(destination)
        raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--directory', required=True, type=Path)
    a = p.parse_args()
    receipt = prepare(ROOT, a.directory)
    print(json.dumps({k: v for k, v in receipt.items() if k != 'migration_sha256'}, indent=2))


if __name__ == '__main__':
    main()
