#!/usr/bin/env python3
"""Local Git, real Ed25519 rejection tests, and isolated GitHub download orchestration."""
import base64
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('historical', ROOT / 'tools/fetch-historical-dist.py')
historical = importlib.util.module_from_spec(spec)
spec.loader.exec_module(historical)
VERSION = '1.5.11'
META = {'edition': 'forum', 'edition_version': VERSION, 'version': '2.1.0', 'upstream_version': '2.1.0', 'channel': 'stable'}
NAME = f'cajeerengine-{VERSION}-dist.zip'


class HistoricalDist(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.repo = self.work / 'git'; self.repo.mkdir()
        self.git('init', '-q'); self.git('config', 'user.email', 'test@example.invalid'); self.git('config', 'user.name', 'Test')
        (self.repo / 'VERSION').write_text('2.1.0\n')
        (self.repo / 'release.json').write_text(json.dumps(META))
        self.git('add', '.'); self.git('commit', '-qm', 'historical'); self.commit = self.git('rev-parse', 'HEAD')
        self.git('tag', 'v' + VERSION)
        (self.repo / 'release.json').write_text(json.dumps(dict(META, edition_version='1.6.0')))
        self.git('commit', '-qam', 'candidate')
        self.key = self.work / 'pub'; self.key.write_text(base64.b64encode(b'a'*32).decode()+'\n')
        self.assets_dir = self.work / 'assets'; self.assets_dir.mkdir()
        self.package = self.assets_dir / NAME
        self.write_zip(META)
        (self.assets_dir / (NAME + '.sig')).write_text('{}')
        self.release = self.release_doc()
        self.output = self.work / 'download'

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, text=True, stderr=subprocess.PIPE).strip()

    def write_zip(self, metadata):
        with zipfile.ZipFile(self.package, 'w') as archive:
            archive.writestr('cajeerengine/release.json', json.dumps(metadata))
        (self.assets_dir / (NAME + '.sha256')).write_text(historical.digest(self.package)+'  '+NAME+'\n')

    def release_doc(self):
        return {'id': 42, 'tag_name': 'v'+VERSION, 'draft': False, 'prerelease': False, 'published_at': '2026-11-24T00:00:00Z',
                'assets': [{'id': i+1, 'name': p.name, 'state': 'uploaded', 'size': p.stat().st_size, 'digest': 'sha256:'+historical.digest(p), 'download_count': 0} for i,p in enumerate(sorted(self.assets_dir.iterdir()))]}

    def test_real_ancestor_and_metadata(self):
        self.assertEqual(historical.historic_identity(self.repo, VERSION), (self.commit, META))
        self.git('tag', '-d', 'v'+VERSION)
        with self.assertRaisesRegex(ValueError, 'Missing or non-ancestor'): historical.historic_identity(self.repo, VERSION)
        self.git('tag', 'v'+VERSION)
        with self.assertRaisesRegex(ValueError, 'identity mismatch'): historical.historic_identity(self.repo, VERSION)

    def test_nonancestor_rejected(self):
        self.git('checkout', '--detach', self.commit)
        (self.repo / 'other').write_text('parallel')
        self.git('add', 'other'); self.git('commit', '-qm', 'parallel')
        self.git('tag', '-f', 'v'+VERSION)
        self.git('checkout', '-')
        with self.assertRaisesRegex(ValueError, 'non-ancestor'): historical.historic_identity(self.repo, VERSION)

    def test_release_metadata(self):
        valid = historical.release_assets(self.release, VERSION, self.commit)
        after = copy.deepcopy(self.release); after['assets'][0]['download_count'] = 1
        self.assertEqual(historical.release_assets(after, VERSION, self.commit), valid)
        for change in ({'draft': True}, {'prerelease': True}, {'published_at': None}, {'tag_name': 'v1.6.0'}, {'assets': self.release['assets'][:-1]}, {'assets': self.release['assets']*2}):
            with self.subTest(change=change), self.assertRaises(ValueError): historical.release_assets(dict(self.release, **change), VERSION, self.commit)

    def fake_transport(self, remote=None, mutate=None, verifier_error=False, verifier_identity=None):
        real_command = historical.command
        real_run = subprocess.run
        calls = []
        def command(root, *args):
            if args[0] == 'git': return real_command(root, *args)
            if args[0] == 'php':
                # The full package inventory verifier is isolated here; the actual
                # cryptographic verifier is exercised separately below.
                if verifier_error: raise subprocess.CalledProcessError(1, args)
                return json.dumps(verifier_identity or {'edition':'forum','edition_version': VERSION,'upstream_version':'2.1.0','sha256': historical.digest(Path(args[2]))})
            calls.append(args)
            if '/commits/' in args[2]: return json.dumps({'sha': remote or self.commit})
            doc = copy.deepcopy(self.release)
            if mutate and sum('/releases/' in a[2] for a in calls) > 1: mutate(doc)
            else: doc['assets'][0]['download_count'] += 1
            return json.dumps(doc)
        def run(args, **kwargs):
            if args[0] != 'gh': return real_run(args, **kwargs)
            self.assertEqual(args[:5], ['gh','release','download','v'+VERSION,'--repo'])
            self.assertEqual(args[5], historical.REPO)
            self.assertEqual(set(args[9::2]), {NAME, NAME+'.sig', NAME+'.sha256'})
            out = Path(args[args.index('--dir')+1])
            for p in self.assets_dir.iterdir(): shutil.copyfile(p, out/p.name)
            return subprocess.CompletedProcess(args, 0)
        return patch.multiple(historical, command=command), patch.object(historical.subprocess, 'run', run)

    def fetch(self, expected_receipt=None, **kwargs):
        first, second = self.fake_transport(**kwargs)
        with first, second: return historical.fetch(self.repo, self.output, self.key, VERSION, expected_receipt)

    def test_exact_candidate_receipt_required(self):
        receipt = self.work / 'expected.json'
        expected = {'version': VERSION, 'commit': self.commit, 'sha256': historical.digest(self.package)}
        receipt.write_text(json.dumps(expected))
        self.assertEqual(self.fetch(expected_receipt=receipt), expected)
        shutil.rmtree(self.output)
        # Even another valid release at the same version cannot replace admitted bytes.
        for change, message in [({'commit':'b'*40}, 'commit differs'),
                                ({'sha256':'0'*64}, 'dist differs'),
                                ({'version':'1.6.0'}, 'Invalid candidate admission receipt'),
                                ({'scope':'offline-backup-only'}, 'Invalid candidate admission receipt')]:
            with self.subTest(change=change):
                receipt.write_text(json.dumps(dict(expected, **change)))
                with self.assertRaisesRegex(ValueError, message):
                    self.fetch(expected_receipt=receipt)
                self.assertFalse(self.output.exists())

    def test_missing_or_symlink_candidate_receipt_is_rejected(self):
        receipt = self.work / 'expected.json'
        with self.assertRaisesRegex(ValueError, 'regular candidate admission receipt'):
            self.fetch(expected_receipt=receipt)
        receipt.symlink_to(self.key)
        with self.assertRaisesRegex(ValueError, 'regular candidate admission receipt'):
            self.fetch(expected_receipt=receipt)
        self.assertFalse(self.output.exists())

    def test_exact_download_and_immutable_receipt(self):
        self.assertEqual(self.fetch(), {'version':VERSION,'commit':self.commit,'sha256':historical.digest(self.package)})
        self.assertEqual((self.output/NAME).read_bytes(), self.package.read_bytes())
        with self.assertRaises(FileExistsError): self.fetch()
        self.assertTrue(self.output.is_dir())

    def test_remote_tag_mismatch(self):
        with self.assertRaisesRegex(ValueError, 'tag differ'): self.fetch(remote='b'*40)
        self.assertFalse(self.output.exists())

    def test_changed_release_cleanup(self):
        with self.assertRaisesRegex(ValueError, 'changed during'): self.fetch(mutate=lambda d: d['assets'][0].update(id=999))
        self.assertFalse(self.output.exists())

    def test_failed_verifier_cleanup(self):
        with self.assertRaises(subprocess.CalledProcessError): self.fetch(verifier_error=True)
        self.assertFalse(self.output.exists())
        with self.assertRaisesRegex(ValueError, 'identity mismatch'): self.fetch(verifier_identity={'edition':'forum'})
        self.assertFalse(self.output.exists())

    def test_tampering_and_wrong_metadata_cleanup(self):
        self.package.write_bytes(b'changed after GitHub listed the asset')
        with self.assertRaisesRegex(ValueError, 'size changed|digest changed'): self.fetch()
        self.assertFalse(self.output.exists())
        self.write_zip(dict(META, channel='rc')); self.release = self.release_doc()
        with self.assertRaisesRegex(ValueError, 'metadata differs'): self.fetch()
        self.assertFalse(self.output.exists())
        self.write_zip(META); (self.assets_dir/(NAME+'.sha256')).write_text('0'*64+'  '+NAME+'\n'); self.release = self.release_doc()
        with self.assertRaisesRegex(ValueError, 'sidecar mismatch'): self.fetch()
        self.assertFalse(self.output.exists())

    def test_preflight_reports_all_missing_inputs(self):
        self.git('tag', '-d', 'v'+VERSION)
        self.key.write_text('')
        real_command = historical.command
        def command(root, *args):
            if args[0] == 'git': return real_command(root, *args)
            if args[0] == 'gh': raise subprocess.CalledProcessError(1, args)
            self.fail('No verifier or download should run during failed preflight')
        with patch.object(historical, 'command', command):
            with self.assertRaises(ValueError) as error:
                historical.fetch(self.repo, self.output, self.key, VERSION)
        message = str(error.exception)
        for expected in ('Missing or non-ancestor historical tag', 'FORUM_RELEASE_TRUSTED_PUBLIC_KEY_B64', 'Published historical release v'+VERSION+' unavailable'):
            self.assertIn(expected, message)
        self.assertFalse(self.output.exists())

    def test_offline_backup_does_not_require_tag_or_contact_github(self):
        self.git('tag', '-d', 'v'+VERSION)
        before = {p.name: p.read_bytes() for p in self.assets_dir.iterdir()}
        real_command = historical.command
        def command(root, *args):
            if args[0] == 'git': return real_command(root, *args)
            if args[0] == 'php':
                return json.dumps({'edition':'forum','edition_version': VERSION,'upstream_version':'2.1.0','sha256':historical.digest(self.package)})
            self.fail('Offline verification must not contact GitHub')
        with patch.object(historical, 'command', command):
            receipt = historical.verify_backup(self.repo, self.assets_dir, self.key, VERSION, self.commit)
            self.assertEqual(receipt, {'version':VERSION,'commit':self.commit,'sha256':historical.digest(self.package),'scope':'offline-backup-only','published':False,'runtime_verified':False})
            self.assertEqual(before, {p.name: p.read_bytes() for p in self.assets_dir.iterdir()})
            self.assertEqual(self.git('tag'), '')
            # Actual archive bytes and the original checksum must agree.
            self.write_zip(dict(META, channel='rc'))
            with self.assertRaisesRegex(ValueError, 'metadata differs'):
                historical.verify_backup(self.repo, self.assets_dir, self.key, VERSION, self.commit)
            self.write_zip(META)
            self.package.write_bytes(b'changed bytes')
            with self.assertRaisesRegex(ValueError, 'sidecar mismatch'):
                historical.verify_backup(self.repo, self.assets_dir, self.key, VERSION, self.commit)

    def test_offline_backup_rejects_wrong_commit_and_key(self):
        with self.assertRaisesRegex(ValueError, 'Expected full historical commit SHA'):
            historical.verify_backup(self.repo, self.assets_dir, self.key, VERSION, self.commit[:7])
        with self.assertRaisesRegex(ValueError, 'Historical tag identity mismatch'):
            historical.verify_backup(self.repo, self.assets_dir, self.key, VERSION, self.git('rev-parse', 'HEAD'))
        self.key.write_text('not a valid key!')
        with self.assertRaisesRegex(ValueError, 'Invalid publisher key'):
            historical.verify_backup(self.repo, self.assets_dir, self.key, VERSION, self.commit)
        self.key.write_text(base64.b64encode(b'a'*32).decode())
        (self.assets_dir/'extra').write_text('unexpected')
        with self.assertRaisesRegex(ValueError, 'exactly dist'):
            historical.verify_backup(self.repo, self.assets_dir, self.key, VERSION, self.commit)

    def test_offline_backup_rejects_conflicting_tag(self):
        # Two ancestors with the same version metadata are not interchangeable.
        self.git('checkout', '--detach', self.commit)
        (self.repo/'extra').write_text('second historical tree')
        self.git('add','extra'); self.git('commit','-qm','other historical commit')
        other = self.git('rev-parse','HEAD')
        (self.repo/'release.json').write_text(json.dumps(dict(META, edition_version='1.6.0')))
        self.git('commit','-qam','later candidate')
        with self.assertRaisesRegex(ValueError, 'Existing historical tag differs'):
            historical.verify_backup(self.repo, self.assets_dir, self.key, VERSION, other)

    def test_offline_backup_uses_real_signature_verifier(self):
        # A valid signature alone cannot admit a ZIP lacking the required inventory.
        self.key.unlink(); secret = self.work/'secret'
        php = r"""require $argv[1].'/core/Console/NativeCli.php';
        \CajeerEngine\Update\ReleaseSignature::generate($argv[2],$argv[3]);
        \CajeerEngine\Update\ReleaseSignature::sign($argv[4],$argv[2]);"""
        with zipfile.ZipFile(self.package,'w') as archive:
            archive.writestr('cajeerengine/release-manifest.json',json.dumps({'edition':'forum','version':VERSION,'mode':'dist','upstream_version':'2.1.0'}))
        subprocess.run(['php','-r',php,str(ROOT),str(secret),str(self.key),str(self.package)],check=True)
        (self.assets_dir/(NAME+'.sha256')).write_text(historical.digest(self.package)+'  '+NAME+'\n')
        before = {p.name: p.read_bytes() for p in self.assets_dir.iterdir()}
        with self.assertRaises(subprocess.CalledProcessError):
            historical.verify_backup(self.repo,self.assets_dir,self.key,VERSION,self.commit)
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.assets_dir.iterdir()})

    def test_real_deploy_verifier_signed_authorization(self):
        # Minimal signed ZIP deliberately lacks the full dist inventory.  Correct
        # authorization must get as far as the inventory check; all others must
        # be rejected earlier by the actual PHP deployment verifier.
        with zipfile.ZipFile(self.package, 'w') as archive:
            archive.writestr('cajeerengine/release-manifest.json', json.dumps({'edition':'forum','version':VERSION,'mode':'dist','upstream_version':'2.1.0'}))
        secret = self.work/'secret'; self.key.unlink()
        php = r'''require $argv[1].'/core/Console/NativeCli.php';
        \CajeerEngine\Update\ReleaseSignature::generate($argv[2],$argv[3]);
        \CajeerEngine\Update\ReleaseSignature::sign($argv[4],$argv[2]);'''
        subprocess.run(['php','-r',php,str(ROOT),str(secret),str(self.key),str(self.package)],check=True)
        sig = Path(str(self.package)+'.sig'); original = json.loads(sig.read_text())
        def verify(version=VERSION):
            p = subprocess.run(['php',str(ROOT/'deploy/verify.php'),str(self.package),str(self.key),historical.digest(self.package),version],capture_output=True,text=True)
            self.assertNotEqual(p.returncode,0); return p.stderr
        self.assertIn('Invalid release manifest identity', verify())
        stripped=dict(original); del stripped['authorization']; sig.write_text(json.dumps(stripped))
        self.assertIn('Missing signed release authorization', verify())
        sig.write_text(json.dumps(original)); self.assertIn('Signed release authorization identity mismatch', verify('1.6.0'))
        # Expired authorization is signed correctly but must still be rejected.
        php = r'''require $argv[1].'/core/Console/NativeCli.php';
        $p=$argv[2];$s=json_decode(file_get_contents($p.'.sig'),true);$key=base64_decode(trim(file_get_contents($argv[3])),true);
        $s['authorization']=\CajeerEngine\Update\ReleaseSignature::authorize(hash_file('sha256',$p),'1.5.11','dist',$key,time()-91*86400);
        file_put_contents($p.'.sig',json_encode($s));'''
        subprocess.run(['php','-r',php,str(ROOT),str(self.package),str(secret)],check=True)
        self.assertIn('expired', verify())


if __name__ == '__main__':
    unittest.main(verbosity=2)
