#!/usr/bin/env python3
"""Restoration orchestration, real publisher keypair validation and fail-closed guards."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('restore', ROOT / 'tools/restore-historical-release.py')
restore = importlib.util.module_from_spec(spec); spec.loader.exec_module(restore)
COMMIT = 'a' * 40
HEAD = 'b' * 40


class RestorationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.backup = Path(self.tmp.name)
        for name in restore.names(): (self.backup / name).write_text(name)
        self.hashes = restore.inventory(self.backup)
        self.key = self.backup.parent / 'test-publisher-key'

    def test_inventory_rejects_missing_extra_and_symlink(self):
        path = self.backup / sorted(self.hashes)[0]
        path.unlink()
        with self.assertRaisesRegex(ValueError, 'nine-file'): restore.inventory(self.backup)
        path.symlink_to(self.backup / sorted(self.hashes)[1])
        with self.assertRaisesRegex(ValueError, 'regular historical asset'): restore.inventory(self.backup)
        path.unlink(); path.write_text(path.name)
        (self.backup / 'unexpected').write_text('x')
        with self.assertRaisesRegex(ValueError, 'nine-file'): restore.inventory(self.backup)

    def test_offline_default_never_calls_remote(self):
        with patch.object(restore, 'verify', return_value=self.hashes), patch.object(restore, 'gh') as gh, patch.object(restore, 'api') as api:
            receipt = restore.restore(ROOT, self.backup, self.key, COMMIT)
            self.assertFalse(receipt['published']); self.assertFalse(receipt['runtime_verified'])
            gh.assert_not_called(); api.assert_not_called()

    def test_remote_tag_conflict_and_transport_failure(self):
        with patch.object(restore, 'api', side_effect=[[{'ref':'refs/tags/'+restore.TAG}], {'sha':HEAD}]), patch.object(restore, 'gh') as gh:
            with self.assertRaisesRegex(ValueError, 'another commit'): restore.remote_state(ROOT, COMMIT)
            gh.assert_not_called()
        with patch.object(restore, 'api', side_effect=subprocess.CalledProcessError(1, 'gh')):
            with self.assertRaises(subprocess.CalledProcessError): restore.remote_state(ROOT, COMMIT)

    def test_remote_inventory_pages(self):
        with patch.object(restore, 'api', return_value=[]), patch.object(restore, 'gh', return_value=json.dumps([[{'tag_name':'v1.0.0'}], [{'tag_name':restore.TAG,'id':4}]])):
            self.assertEqual(restore.remote_state(ROOT, COMMIT), (False, {'tag_name':restore.TAG,'id':4}))

    def test_draft_published_only_after_verified_bytes(self):
        draft = {'id':5,'tag_name':restore.TAG,'draft':True,'prerelease':False,'assets':[]}
        public = dict(draft, draft=False, published_at='2026-11-24T00:00:00Z')
        events = []
        def gh(root, *args): events.append(args); return ''
        def remote_files(root, release, hashes): events.append(('verify', release['draft']))
        with patch.object(restore, 'verify', return_value=self.hashes), patch.object(restore, 'api', return_value={'sha':HEAD}), patch.object(restore, 'remote_state', side_effect=[(False,None),(True,None),(True,draft),(True,draft),(True,public)]), patch.object(restore, 'gh', side_effect=gh), patch.object(restore, 'verify_remote_files', side_effect=remote_files), patch.object(restore.historical, 'command', return_value=HEAD), patch.object(restore.historical, 'historic_identity', return_value=(COMMIT, {})), patch.object(restore.historical, 'fetch', return_value={'commit':COMMIT,'sha256':self.hashes[f'cajeerengine-{restore.VERSION}-dist.zip']}):
            receipt = restore.restore(ROOT, self.backup, self.key, COMMIT, True)
        self.assertTrue(receipt['published']); self.assertFalse(receipt['runtime_verified'])
        self.assertEqual([e[:2] for e in events], [('api','--method'),('release','create'),('verify',True),('release','edit'),('verify',False)])
        self.assertIn('--latest=false', events[1]); self.assertIn('--verify-tag', events[1]); self.assertIn('--latest=false', events[3])

    def test_bad_draft_never_publishes(self):
        draft = {'id':5,'tag_name':restore.TAG,'draft':True,'prerelease':False}
        with patch.object(restore, 'verify', return_value=self.hashes), patch.object(restore, 'api', return_value={'sha':HEAD}), patch.object(restore, 'remote_state', return_value=(True,draft)), patch.object(restore, 'gh') as gh, patch.object(restore, 'verify_remote_files', side_effect=ValueError('bad bytes')), patch.object(restore.historical, 'command', return_value=HEAD):
            with self.assertRaisesRegex(ValueError, 'bad bytes'): restore.restore(ROOT, self.backup, self.key, COMMIT, True)
            gh.assert_not_called()

    def test_draft_identity_ignores_download_count_not_asset_digest(self):
        draft = {'id':5,'tag_name':restore.TAG,'draft':True,'prerelease':False,'assets':[{'id':2,'name':'file','state':'uploaded','size':4,'digest':'sha256:a','download_count':0}]}
        other = json.loads(json.dumps(draft)); other['assets'][0]['download_count']=1
        self.assertEqual(restore.release_identity(draft), restore.release_identity(other))
        other['assets'][0]['digest']='sha256:b'
        self.assertNotEqual(restore.release_identity(draft), restore.release_identity(other))

    def test_real_keypair(self):
        code = '$p=sodium_crypto_sign_keypair(); echo base64_encode(sodium_crypto_sign_secretkey($p)),"\\n",base64_encode(sodium_crypto_sign_publickey($p));'
        secret, public = subprocess.check_output(['php','-r',code],text=True).splitlines()
        def check(s, p):
            return subprocess.run(['php',str(ROOT/'tools/check-release-keypair.php')],env=dict(os.environ,RELEASE_SECRET_B64=s,RELEASE_PUBLIC_B64=p),capture_output=True,text=True)
        valid = check(secret, public)
        self.assertEqual(valid.returncode,0,valid.stderr); self.assertNotIn(secret,valid.stdout+valid.stderr)
        for s,p in [('',public),(secret,''),(secret,base64.b64encode(b'a'*32).decode()),(base64.b64encode(b'a'*32+base64.b64decode(public)).decode(),public)]:
            failed=check(s,p); self.assertNotEqual(failed.returncode,0); self.assertNotIn(secret,failed.stdout+failed.stderr)


if __name__ == '__main__': unittest.main(verbosity=2)
