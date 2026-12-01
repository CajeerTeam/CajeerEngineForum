#!/usr/bin/env python3
"""Bind source-only CI to the approved disposable transition and exact signed test ZIP.

This is NOT a historical release admission mechanism. Production still requires
fetch-historical-dist.py and the independently provisioned publisher key.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import zipfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BASELINE = '51f64a812b665b98c657b4bf667b4fcb8d6b45fb'
VERSION = '1.5.12'  # disposable transition only, NEVER original 1.5.11
HISTORICAL = '1.5.11'
TARGET = '1.6.0'
NAME = f'cajeerengine-{VERSION}-dist.zip'
SPEC = importlib.util.spec_from_file_location('historical', ROOT / 'tools/fetch-historical-dist.py')
historical = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(historical)
RECOVERY_SPEC = importlib.util.spec_from_file_location('recovery', ROOT / 'tools/prepare-recovery-baseline.py')
recovery = importlib.util.module_from_spec(RECOVERY_SPEC)
RECOVERY_SPEC.loader.exec_module(recovery)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True, timeout=60).strip()


def read(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 8192,
            'Missing or invalid CI receipt: ' + path.name)
    return json.loads(path.read_text())


def write(path, data):
    with path.open('x') as stream:
        json.dump(data, stream, sort_keys=True)
        stream.write('\n')


def sha(path):
    require(path.is_file() and not path.is_symlink(), 'Missing or invalid file: ' + path.name)
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def scope(root, env):
    flag = env.get('FORUM_RELEASE_CERTIFICATION')
    require(flag in ('true', 'false'), 'Explicit CI qualification scope required')
    ref, event = env['GITHUB_REF'], env['GITHUB_EVENT_NAME']
    if ref.startswith('refs/tags/'):
        require(flag == 'true' and event == 'push' and ref == 'refs/tags/v' + TARGET,
                'Release tags must undergo production certification')
    if flag == 'true':
        require(event == 'push' and ref in ('refs/heads/main', 'refs/tags/v' + TARGET),
                'Production qualification requires a main or release tag push')
    commit = env['GITHUB_SHA']
    require(re.fullmatch('[a-f0-9]{40}', commit) and git(root, 'rev-parse', 'HEAD') == commit,
            'CI checkout is not the selected commit')
    run = env['GITHUB_RUN_ID']
    require(re.fullmatch('[1-9][0-9]*', run), 'Invalid CI run ID')
    return {'schema': 1, 'scope': 'publisher-certification' if flag == 'true' else 'source-qualification-only',
            'commit': commit, 'ref': ref, 'event': event, 'run_id': run, 'version': TARGET}


def check_scope(candidate, root, env, production):
    actual = read(candidate / 'ci-scope.json')
    require(actual == scope(root, env), 'Candidate qualification scope/checkout/run mismatch')
    require(actual['scope'] == ('publisher-certification' if production else 'source-qualification-only'),
            'Candidate is not eligible for this qualification scope')
    return actual


def require_production(candidate, commit, run, ref=None):
    actual = read(candidate / 'ci-scope.json')
    require(actual.get('schema') == 1 and actual.get('scope') == 'publisher-certification'
            and actual.get('version') == TARGET and actual.get('event') == 'push'
            and actual.get('commit') == commit and actual.get('run_id') == run
            and actual.get('ref') in ('refs/heads/main', 'refs/tags/v' + TARGET)
            and (ref is None or actual.get('ref') == ref),
            'Source qualification is not production certification')
    historical.read_expected_receipt(candidate / 'historical-baseline.json', HISTORICAL)
    require(not (candidate / 'source-baseline.json').exists(), 'Source-only baseline cannot certify a release')
    return actual


def metadata(root, commit=BASELINE):
    require(commit != git(root, 'rev-parse', 'HEAD'), 'Transition source must precede target HEAD')
    return historical.commit_identity(root, TARGET, commit)


def extract(root, destination, commit=BASELINE):
    metadata(root, commit)
    require(not destination.exists() and not destination.is_symlink(), 'Refusing to overwrite transition source')
    require(not destination.resolve().is_relative_to(root.resolve()), 'Transition must be outside source checkout')
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Use the already-tested recovery generator, preserving migration bytes and
    # explicitly identifying the new test-only version. No original ZIP is forged.
    with tempfile.TemporaryDirectory(prefix='ci-transition-', dir=destination.parent) as tmp:
        workspace = Path(tmp) / 'prepared'
        recovery.prepare(root, workspace, commit)
        (workspace / 'baseline').rename(destination)


def verify_package(root, package, public_key, digest):
    verified = json.loads(subprocess.check_output(['php', str(root / 'deploy/verify.php'),
                         str(package), str(public_key), digest, VERSION], text=True, timeout=120))
    require(verified == {'edition': 'forum', 'edition_version': VERSION,
                         'upstream_version': metadata(root)['upstream_version'], 'sha256': digest},
            'Unexpected signed transition identity')
    with zipfile.ZipFile(package) as archive:
        meta = json.loads(archive.read('cajeerengine/release.json'))
        expected = f'Forum Edition {VERSION}: new recovery transition candidate from tested {TARGET} source {BASELINE}; not a historical release and not production-certified.'
        require(meta.get('stability') == 'production-qualification-required'
                and meta.get('product_changes', [None])[0] == expected,
                'Missing explicit transition provenance')


def receipt(root, directory, candidate, env, verifier=verify_package, commit=BASELINE):
    identity = check_scope(candidate, root, env, False)
    metadata(root, commit)
    require(not (candidate / 'historical-baseline.json').exists(), 'Mixed source and published baseline evidence')
    key = candidate / 'ci-release.pub'
    historical.validate_key(key)
    package = directory / NAME
    files = {name: sha(directory / name) for name in (NAME, NAME+'.sig', NAME+'.sha256')}
    checksum = directory / (NAME + '.sha256')
    require(checksum.stat().st_size <= 1024 and checksum.read_text().strip() == files[NAME]+'  '+NAME,
            'Source baseline checksum sidecar mismatch')
    verifier(root, package, key, files[NAME])
    return {'schema': 1, 'scope': 'source-qualification-only', 'published': False,
            'version': VERSION, 'source_version': TARGET, 'commit': commit, 'target_commit': identity['commit'],
            'historical_release': False,
            'target_dist_sha256': sha(candidate / f'cajeerengine-{TARGET}-dist.zip'),
            'test_key_sha256': sha(key), 'run_id': identity['run_id'], 'files': files}


def record(root, directory, candidate, env, verifier=verify_package, commit=BASELINE):
    data = receipt(root, directory, candidate, env, verifier, commit)
    write(candidate / 'source-baseline.json', data)
    return data


def verify(root, directory, candidate, env, verifier=verify_package, commit=BASELINE):
    data = receipt(root, directory, candidate, env, verifier, commit)
    require(read(candidate / 'source-baseline.json') == data, 'Source baseline differs from candidate admission')
    return data


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('scope').add_argument('--output', type=Path, required=True)
    sub.add_parser('extract').add_argument('--directory', type=Path, required=True)
    for name in ('record', 'verify'):
        cmd = sub.add_parser(name)
        cmd.add_argument('--directory', type=Path, required=True)
        cmd.add_argument('--candidate', type=Path, required=True)
    production = sub.add_parser('require-production')
    production.add_argument('--candidate', type=Path, required=True)
    production.add_argument('--commit', default=os.getenv('GITHUB_SHA'))
    production.add_argument('--run', default=os.getenv('GITHUB_RUN_ID'))
    production.add_argument('--ref', default=os.getenv('GITHUB_REF'))
    args = p.parse_args()
    if args.command == 'scope':
        write(args.output, scope(ROOT, os.environ))
    elif args.command == 'extract':
        require(scope(ROOT, os.environ)['scope'] == 'source-qualification-only', 'Cannot rebuild historical production baseline')
        extract(ROOT, args.directory)
    elif args.command == 'require-production':
        require_production(args.candidate, args.commit, args.run, args.ref)
    else:
        action = record if args.command == 'record' else verify
        print(json.dumps(action(ROOT, args.directory, args.candidate, os.environ), sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as error:
        print('CI baseline rejected: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
