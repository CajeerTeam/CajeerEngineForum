#!/usr/bin/env python3
"""Exercise the transition generator with a real immutable Git history and real assets."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('recovery', ROOT / 'tools/prepare-recovery-baseline.py')
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


class RecoveryBaseline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.parent = Path(self.tmp.name)
        self.repo = self.parent / 'repo'
        self.repo.mkdir()
        for name in ('VERSION', 'release.json', 'README.md', 'CHANGELOG.md'):
            shutil.copyfile(ROOT / name, self.repo / name)
        for name in ('admin/static', 'admin/scripts', 'public/admin', 'migrations'):
            shutil.copytree(ROOT / name, self.repo / name)
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Test')
        self.git('add', '.')
        self.git('commit', '-qm', 'source fixture')
        self.sha = self.git('rev-parse', 'HEAD')
        self.out = self.parent / 'out'

    def git(self, *args):
        return recovery.git(self.repo, *args)

    def prepare(self):
        return recovery.prepare(self.repo, self.out, self.sha)

    def test_exact_snapshot_and_distinct_version(self):
        orig = (self.repo / 'release.json').read_bytes()
        (self.repo / 'release.json').write_text('{}')  # dirty checkout must not leak
        receipt = self.prepare()
        self.assertEqual((self.out/'target/release.json').read_bytes(), orig)
        meta = json.loads((self.out/'baseline/release.json').read_text())
        self.assertEqual(meta['edition_version'], '1.5.12')
        self.assertEqual(meta['upstream_version'], '2.1.0')
        self.assertEqual(meta['upgrade_compatibility']['min_from'], '1.5.11')
        self.assertIn('1.5.12-dist.zip', meta['distribution']['dist_artifact'])
        self.assertIn(self.sha, meta['product_changes'][0])
        self.assertFalse(receipt['published'])
        self.assertFalse(receipt['production_certified'])
        self.assertFalse(receipt['historical_release'])
        self.assertEqual(recovery.migration_inventory(self.out/'target'), recovery.migration_inventory(self.out/'baseline'))
        self.assertEqual(receipt['migration_count'], len(recovery.migration_inventory(self.repo)))
        self.assertIn("const FORUM_EDITION = '1.5.12'", (self.out/'baseline/public/admin/assets/admin-app.js').read_text())
        self.assertIn('Qualification-only', (self.out/'baseline/README.md').read_text())
        self.assertEqual(json.loads((self.out/'recovery-source.json').read_text()), receipt)
        self.assertEqual((self.repo/'release.json').read_text(), '{}')

    def test_generated_edition_passes_actual_changelog_doctor_check(self):
        self.prepare()
        baseline = self.out / 'baseline'
        self.assertIn('## [1.5.12]', (baseline / 'CHANGELOG.md').read_text())
        self.assertNotIn('## [1.5.12]', (self.out / 'target/CHANGELOG.md').read_text())
        self.assertIn('## [1.6.0]', (baseline / 'CHANGELOG.md').read_text())
        # Invoke the actual PHP doctor dependency against the generated edition,
        # independent of Composer/DB. Other checks need the full dist and run in CI.
        code = r'''require $argv[1].'/core/Rc/CheckResult.php';
            require $argv[1].'/core/Rc/OperationsDocsVerifier.php';
            require $argv[1].'/core/Forum/ForumVersion.php';
            require $argv[1].'/core/Rc/DocsVerifier.php';
            foreach ((new CajeerEngine\Rc\DocsVerifier($argv[2]))->verify() as $check) {
                if ($check->name === 'changelog.current') {echo $check->status; exit($check->status === 'pass' ? 0 : 1);}
            }
            exit(2);'''
        result = subprocess.run(['php', '-r', code, str(ROOT), str(baseline)],
                                check=True, text=True, capture_output=True)
        self.assertEqual(result.stdout, 'pass')

    def test_existing_transition_heading_rejected(self):
        path = self.repo / 'CHANGELOG.md'
        path.write_text('## [1.5.12] — conflicting edition\n' + path.read_text())
        self.git('commit', '-qam', 'conflicting changelog')
        self.sha = self.git('rev-parse', 'HEAD')
        with self.assertRaisesRegex(ValueError, 'already exists in source changelog'):
            self.prepare()
        self.assertFalse(self.out.exists())

    def test_refuse_existing_output(self):
        self.out.mkdir(); marker = self.out/'keep'; marker.write_text('safe')
        with self.assertRaises(FileExistsError): self.prepare()
        self.assertEqual(marker.read_text(), 'safe')

    def test_refuse_output_in_repo(self):
        with self.assertRaisesRegex(ValueError, 'outside'):
            recovery.prepare(self.repo, self.repo/'new', self.sha)
        self.assertFalse((self.repo/'new').exists())

    def test_refuse_existing_tag(self):
        self.git('tag','v1.5.12')
        with self.assertRaisesRegex(ValueError, 'already has a tag'): self.prepare()
        self.assertFalse(self.out.exists())

    def test_refuse_symbolic_ref(self):
        with self.assertRaisesRegex(ValueError, 'full immutable'):
            recovery.prepare(self.repo, self.out, 'HEAD')
        self.assertFalse(self.out.exists())

    def test_refuse_nonancestor(self):
        (self.repo/'README.md').write_text('branch')
        self.git('commit','-qam','parallel')
        other = self.git('rev-parse','HEAD')
        self.git('checkout','-q','--detach',self.sha)
        with self.assertRaises(subprocess.CalledProcessError): recovery.prepare(self.repo,self.out,other)
        self.assertFalse(self.out.exists())

    def test_edition_marker_failure_cleans_partial_output(self):
        p=self.repo/'admin/static/assets/admin-app.js'
        p.write_text(p.read_text().replace("const FORUM_EDITION = '1.6.0'", "const FORUM_EDITION = '9.9.9'"))
        self.git('commit','-qam','wrong ACP version')
        self.sha=self.git('rev-parse','HEAD')
        with self.assertRaisesRegex(ValueError,'edition marker'): self.prepare()
        self.assertFalse(self.out.exists())


if __name__ == '__main__':
    unittest.main()
