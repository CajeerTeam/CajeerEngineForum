#!/usr/bin/env python3
"""Exercise the CI-only baseline admission and production exclusion using real Git."""
import base64
import importlib.util
import json
import os
import shutil
import textwrap
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('ci_baseline', ROOT / 'tools/ci-source-baseline.py')
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


class SourceBaseline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.root = self.work / 'repo'; self.root.mkdir()
        self.git('init', '-q'); self.git('config', 'user.email', 'test@example.invalid'); self.git('config', 'user.name', 'Test')
        for name in ('VERSION', 'release.json', 'README.md', 'CHANGELOG.md'):
            shutil.copyfile(ROOT/name, self.root/name)
        for name in ('admin/static', 'admin/scripts', 'public/admin', 'migrations'):
            shutil.copytree(ROOT/name, self.root/name)
        self.meta = json.loads((self.root/'release.json').read_text())
        self.git('add', '.'); self.git('commit', '-qm', 'tested source'); self.old = self.git('rev-parse', 'HEAD')
        (self.root / 'new.txt').write_text('target')
        self.git('add','.'); self.git('commit', '-qm', 'target'); self.head = self.git('rev-parse', 'HEAD')
        self.env = {'FORUM_RELEASE_CERTIFICATION':'false', 'GITHUB_EVENT_NAME':'push', 'GITHUB_REF':'refs/heads/main', 'GITHUB_SHA':self.head, 'GITHUB_RUN_ID':'42'}
        self.candidate = self.work / 'candidate'; self.candidate.mkdir()
        self.baseline = self.work / 'baseline'; self.baseline.mkdir()
        ci.write(self.candidate/'ci-scope.json', ci.scope(self.root,self.env))
        (self.candidate/'ci-release.pub').write_text(base64.b64encode(b'a'*32).decode()+'\n')
        (self.candidate/f'cajeerengine-{ci.TARGET}-dist.zip').write_bytes(b'target bytes')
        self.package = self.baseline/ci.NAME; self.package.write_bytes(b'baseline bytes')
        (self.baseline/(ci.NAME+'.sig')).write_bytes(b'signature fixture')
        self.checksum = self.baseline/(ci.NAME+'.sha256'); self.update_checksum()
        # Only the external PHP full ZIP verifier is isolated; Git, scope, keys,
        # package inventory, checksums and candidate receipt are real.
        self.calls = []

    def git(self,*args):
        return subprocess.check_output(['git',*args],cwd=self.root,text=True,stderr=subprocess.PIPE).strip()

    def update_checksum(self):
        self.checksum.write_text(ci.sha(self.package)+'  '+ci.NAME+'\n')

    def verifier(self, root, package, key, digest):
        self.assertEqual(root,self.root)
        self.assertEqual(package,self.package)
        self.assertEqual(key,self.candidate/'ci-release.pub')
        self.assertEqual(digest,ci.sha(package))
        self.calls.append(digest)

    def record(self):
        return ci.record(self.root,self.baseline,self.candidate,self.env,self.verifier,self.old)

    def verify(self):
        return ci.verify(self.root,self.baseline,self.candidate,self.env,self.verifier,self.old)

    def test_extract_real_predecessor_without_retag(self):
        out = self.work/'source'; ci.extract(self.root,out,self.old)
        self.assertEqual(json.loads((out/'release.json').read_text())['edition_version'],ci.VERSION)
        self.assertEqual(ci.recovery.migration_inventory(out),ci.recovery.migration_inventory(self.root))
        self.assertEqual(json.loads((self.root/'release.json').read_text()),self.meta)
        self.assertEqual(self.git('tag','--list'),'')
        self.assertEqual(self.git('rev-parse','HEAD'),self.head)
        with self.assertRaises(ValueError): ci.extract(self.root,out,self.old)

    def test_wrong_version_or_nonancestor(self):
        with self.assertRaises(ValueError): ci.extract(self.root,self.work/'wrong',self.head)
        self.git('checkout','--detach',self.old)
        (self.root/'other').write_text('parallel'); self.git('add','.'); self.git('commit','-qm','parallel')
        other=self.git('rev-parse','HEAD'); self.git('checkout','--detach',self.head)
        with self.assertRaises(subprocess.CalledProcessError): ci.extract(self.root,self.work/'nonancestor',other)

    def test_shared_baseline_and_exact_receipt(self):
        row=self.record(); self.assertEqual(self.verify(),row)
        self.assertEqual(row['commit'],self.old); self.assertFalse(row['published']); self.assertFalse(row['historical_release'])
        self.assertEqual(row['scope'],'source-qualification-only')
        self.assertEqual(len(self.calls),2)

    def test_dist_replacement_even_with_updated_checksum(self):
        self.record(); self.package.write_bytes(b'new baseline bytes'); self.update_checksum()
        with self.assertRaisesRegex(ValueError,'differs'): self.verify()

    def test_signature_replacement(self):
        self.record(); (self.baseline/(ci.NAME+'.sig')).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'differs'): self.verify()

    def test_target_or_key_replacement(self):
        self.record(); target=self.candidate/f'cajeerengine-{ci.TARGET}-dist.zip'; target.write_bytes(b'wrong')
        with self.assertRaisesRegex(ValueError,'differs'): self.verify()
        target.write_bytes(b'target bytes'); (self.candidate/'ci-release.pub').write_text(base64.b64encode(b'b'*32).decode()+'\n')
        with self.assertRaisesRegex(ValueError,'differs'): self.verify()

    def test_other_run_and_failed_verifier(self):
        self.record(); self.env['GITHUB_RUN_ID']='43'
        with self.assertRaisesRegex(ValueError,'scope/checkout/run'): self.verify()
        self.env['GITHUB_RUN_ID']='42'
        with self.assertRaises(subprocess.CalledProcessError):
            ci.verify(self.root,self.baseline,self.candidate,self.env,lambda *_: (_ for _ in ()).throw(subprocess.CalledProcessError(1,'php')),self.old)

    def test_tag_cannot_enter_source_mode(self):
        self.env['GITHUB_REF']='refs/tags/v'+ci.TARGET
        with self.assertRaisesRegex(ValueError,'tags must'): ci.scope(self.root,self.env)
        self.env['FORUM_RELEASE_CERTIFICATION']='true'
        self.assertEqual(ci.scope(self.root,self.env)['scope'],'publisher-certification')
        self.env['GITHUB_EVENT_NAME']='workflow_dispatch'
        with self.assertRaises(ValueError): ci.scope(self.root,self.env)

    def test_nonmain_production_and_missing_scope_rejected(self):
        self.env['FORUM_RELEASE_CERTIFICATION']='true'; self.env['GITHUB_REF']='refs/heads/dev'
        with self.assertRaises(ValueError): ci.scope(self.root,self.env)
        del self.env['FORUM_RELEASE_CERTIFICATION']
        with self.assertRaises(ValueError): ci.scope(self.root,self.env)

    def test_source_candidate_never_publishable(self):
        self.record()
        with self.assertRaisesRegex(ValueError,'not production'): ci.require_production(self.candidate,self.head,'42')

    def test_production_receipt_must_be_real_scope_and_same_run(self):
        self.env['FORUM_RELEASE_CERTIFICATION']='true'
        (self.candidate/'ci-scope.json').unlink(); ci.write(self.candidate/'ci-scope.json',ci.scope(self.root,self.env))
        with self.assertRaises(ValueError): ci.require_production(self.candidate,self.head,'42')
        ci.write(self.candidate/'historical-baseline.json',{'version':ci.HISTORICAL,'commit':self.old,'sha256':'a'*64})
        ci.require_production(self.candidate,self.head,'42','refs/heads/main')
        with self.assertRaises(ValueError): ci.require_production(self.candidate,self.head,'43','refs/heads/main')
        ci.write(self.candidate/'source-baseline.json',{})
        with self.assertRaisesRegex(ValueError,'Source-only'): ci.require_production(self.candidate,self.head,'42')


class WorkflowGate(unittest.TestCase):
    def gate(self, production, certification, changes=None):
        workflow = (ROOT / '.github/workflows/forum-ci.yml').read_text()
        gate = workflow.split('  forum-required:\n',1)[1].split('        run: |\n',1)[1]
        shell = textwrap.dedent(gate)
        env = os.environ | dict.fromkeys(('SQLITE','POSTGRES','MYSQL','BROWSER','RELEASE','HOST','CONTAINERS','CONTAINER_UPGRADE','BACKUP_S3','MONITORING','STAGING','RELEASE_CANDIDATE'),'success')
        env.update(FORUM_RELEASE_CERTIFICATION=production, CANDIDATE_SCOPE=production, CERTIFICATION=certification)
        env.update(changes or {})
        return subprocess.run(['bash','-e','-c',shell],env=env,capture_output=True,text=True).returncode

    def test_source_mode_all_functional_jobs_required(self):
        self.assertEqual(self.gate('false','skipped'),0)
        for job in ('SQLITE','POSTGRES','MYSQL','BROWSER','RELEASE','HOST','CONTAINERS','CONTAINER_UPGRADE','BACKUP_S3','MONITORING','STAGING','RELEASE_CANDIDATE'):
            for result in ('failure','skipped','cancelled'):
                with self.subTest(job=job,result=result):
                    self.assertNotEqual(self.gate('false','skipped',{job:result}),0)

    def test_production_cannot_skip_certification(self):
        self.assertEqual(self.gate('true','success'),0)
        for result in ('failure','skipped','cancelled'):
            self.assertNotEqual(self.gate('true',result),0)
        self.assertNotEqual(self.gate('true','success',{'RELEASE':'failure'}),0)
        self.assertNotEqual(self.gate('false','success'),0)
        self.assertNotEqual(self.gate('false','skipped',{'CANDIDATE_SCOPE':'true'}),0)
        self.assertNotEqual(self.gate('','skipped'),0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
