#!/usr/bin/env python3
"""Release-chain admission negative tests; physical SQL/HTTP runs in CI."""
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parent))
from release_acceptance import verify_release_sequence, chain_receipt, enable_legacy_pgsql_fts_compat

class UpgradeChainRegression(unittest.TestCase):
    def test_forum_import_cli_gate_and_exclusive_lease(self):
        import fcntl
        import shutil
        from release_acceptance import ROOT, env_for_test
        with tempfile.TemporaryDirectory() as temp:
            site=Path(temp)
            for name in ('bin','core','config'):
                shutil.copytree(ROOT/name,site/name)
            for name in ('VERSION','release.json'):
                shutil.copy2(ROOT/name,site/name)
            storage=site/'storage/app'; (storage/'updates').mkdir(parents=True)
            (storage/'extensions').mkdir()
            env=env_for_test() | {'FORUM_IMPORT_SOURCE_DSN':''}
            args=['forum:import:run','--platform=xenforo','--snapshot=cli-gate','--confirm=import-xenforo','--json']
            def run(*cmd):
                result=subprocess.run(['php',str(site/'bin/cajeer'),*cmd],cwd=site,env=env,capture_output=True,text=True,timeout=10)
                self.assertNotEqual(result.returncode,0)
                return result.stderr
            self.assertIn('Enable maintenance and drain',run(*args))
            marker=storage/'maintenance.json';marker.write_text('{}')
            # Missing DSN is a real validation failure reached only AFTER the
            # maintenance and exclusive-lease gates (no PDO driver is needed).
            self.assertIn('Set FORUM_IMPORT_SOURCE_DSN',run(*args))
            self.assertIn('Maintenance active; CLI writes disabled',run('queue:push'))
            with (storage/'operations.lock').open('r+') as lock:
                fcntl.flock(lock,fcntl.LOCK_SH|fcntl.LOCK_NB)
                self.assertIn('Another operation is running',run(*args))
                fcntl.flock(lock,fcntl.LOCK_UN)
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                fcntl.flock(lock,fcntl.LOCK_UN)
            for journal in (storage/'updates/active.json',storage/'backup-restore.json'):
                journal.write_text('{}')
                self.assertIn('Recovery required',run(*args))
                journal.unlink()
            extension=storage/'extensions/deployment.json';extension.write_text('{}')
            self.assertIn('Enable maintenance and drain',run(*args))
            extension.unlink()
            self.assertIn('Set FORUM_IMPORT_SOURCE_DSN',run(*args))

    def test_acceptance_preserves_bearer_and_uses_assured_cookie_for_mutation(self):
        from unittest.mock import patch
        from release_acceptance import Client, AcceptanceActor, NetworkClient
        from run import AssuredSession
        actor=AcceptanceActor('original-token','test@example.test','test-password')
        browser=AssuredSession('ce_session=browser-token','csrf')
        client=Client('http://127.0.0.1:1234')
        with patch.object(client,'requires_assurance',return_value=True), \
             patch.object(client,'assured_actor',return_value=browser) as assure, \
             patch.object(NetworkClient,'request',return_value=({'data':{}},{})) as send:
            client.request('GET','/auth/me',token=actor)
            self.assertIs(send.call_args.args[4],actor)
            assure.assert_not_called()
            client.request('POST','/users',201,{'name':'user'},token=actor)
            self.assertIs(send.call_args.args[4],browser)
            assure.assert_called_once_with(actor)
            # Plain bearer tests are never silently upgraded.
            client.request('POST','/users',403,{},token='machine-token')
            self.assertEqual(send.call_args.args[4],'machine-token')
            self.assertEqual(assure.call_count,1)
            send.side_effect=AssertionError('POST /users: expected 201, got 403')
            with self.assertRaisesRegex(AssertionError,'got 403'):
                client.request('POST','/users',201,{},token=actor)
            self.assertEqual(send.call_count,4)  # No replay of a failed business operation.
        with patch.object(client,'requires_assurance',return_value=False), \
             patch.object(client,'assured_actor') as assure, patch.object(NetworkClient,'request') as send:
            client.request('POST','/users',201,{},token=actor)
            self.assertIs(send.call_args.args[4],actor); assure.assert_not_called()

    def test_acceptance_refreshes_expired_assurance_and_reauthenticates_after_restore(self):
        from unittest.mock import patch, Mock
        from release_acceptance import Client, AcceptanceActor
        from run import AssuredSession
        actor=AcceptanceActor('original-token','test@example.test','test-password')
        client=Client('http://127.0.0.1:1234')
        first=AssuredSession('ce_session=first','csrf1'); second=AssuredSession('ce_session=second','csrf2')
        probe=Mock(); probe.assured_login.return_value=first
        with patch('release_acceptance.NetworkClient',return_value=probe):
            self.assertIs(client.assured_actor(actor),first)
            self.assertIs(client.assured_actor(actor),first)
            probe.assured_login.assert_called_once_with(actor.email,actor.password)
            probe.call.assert_not_called()
            actor.checked.clear()
            probe.call.side_effect=[{'fresh':False},{'fresh':True}]
            self.assertIs(client.assured_actor(actor),first)
            self.assertEqual(probe.call.call_args.args[:3],('POST','/auth/assurance/confirm',200))
            self.assertIs(probe.call.call_args.kwargs['token'],first)
            actor.checked.clear()
            probe.call.side_effect=AssertionError('GET /auth/assurance: expected 200, got 401')
            probe.assured_login.return_value=second
            self.assertIs(client.assured_actor(actor),second)
            self.assertEqual(str(actor),'original-token')
            actor.checked.clear()
            probe.call.side_effect=AssertionError('GET /auth/assurance: expected 200, got 503')
            with self.assertRaisesRegex(AssertionError,'got 503'):
                client.assured_actor(actor)
            self.assertEqual(probe.assured_login.call_count,2)

    def test_queue_wait_crosses_deduplication_slot(self):
        from unittest.mock import Mock, patch
        from release_acceptance import await_queue_result
        client=Mock(); client.call.return_value={'ok':True,'failed':0,'forum_notifications_processed':0}
        clock=[0.0]
        # A wakeup is already consumed in the current 10-second slot.
        def ready(): return {'post_id':'wanted'} if clock[0]>=10 else None
        def sleep(seconds): clock[0]+=seconds
        with patch('release_acceptance.time.monotonic',side_effect=lambda:clock[0]), \
             patch('release_acceptance.time.sleep',side_effect=sleep):
            self.assertEqual(await_queue_result(client,'admin',ready,'missing'),{'post_id':'wanted'})
        self.assertEqual(client.call.call_count,11)
        self.assertEqual(client.call.call_args.kwargs['token'],'admin')

    def test_queue_wait_rejects_worker_failure_even_if_result_exists(self):
        from unittest.mock import Mock
        from release_acceptance import await_queue_result
        for result in ({'failed':1}, {'failed':0,'ok':False}, {'failed':0,'backend_unavailable':True}):
            with self.subTest(result=result):
                client=Mock();client.call.return_value=result;ready=Mock(return_value=True)
                with self.assertRaisesRegex(RuntimeError,'queue worker failed'):
                    await_queue_result(client,'admin',ready,'missing')
                ready.assert_not_called()

    def test_queue_wait_timeout_is_failure(self):
        from unittest.mock import Mock, patch
        from release_acceptance import await_queue_result
        client=Mock();client.call.return_value={'failed':0,'processed':99}
        clock=[0.0]
        with patch('release_acceptance.time.monotonic',side_effect=lambda:clock[0]), \
             patch('release_acceptance.time.sleep',side_effect=lambda n:clock.__setitem__(0,clock[0]+n)):
            with self.assertRaisesRegex(RuntimeError,'target never delivered'):
                await_queue_result(client,'admin',lambda:None,'target never delivered',timeout=3)
        self.assertEqual(client.call.call_count,4)

    def test_queue_wait_requires_specific_notifications_and_all_variants(self):
        from unittest.mock import Mock, patch
        from release_acceptance import await_notifications, await_image_variants
        c=Mock();work={'failed':0,'forum_notifications_processed':99}
        wrong={'items':[{'post_id':'wanted','kind':'reply'}]}
        right={'items':[{'post_id':'wanted','kind':'accepted'}]}
        c.call.side_effect=[work,wrong,work,right]
        with patch('release_acceptance.time.sleep'):
            self.assertEqual(await_notifications(c,'admin','member',['wanted'],'missing',kind='accepted'),right)
        self.assertEqual(c.call.call_count,4)
        c.reset_mock(); c.call.side_effect=[work,{'variants':{'thumbnail':{}}},work,{'variants':{'thumbnail':{},'medium':{},'large':{}}}]
        with patch('release_acceptance.time.sleep'):
            self.assertEqual(set(await_image_variants(c,'admin','member','image','missing')),{'thumbnail','medium','large'})
        self.assertEqual(c.call.call_count,4)

    def test_supported_chronological_versions(self):
        verify_release_sequence(['0.8.7','0.9.2','0.9.8','0.9.9','1.0.0'])

    def test_out_of_order_or_equal_versions_rejected(self):
        for versions in (['0.9.7','0.9.7'],['0.9.9','0.9.8'],
                         ['0.8.7','0.9.9','0.9.2'],['0.8.7','1.0.0-rc.2'],
                         ['01.9.8','0.9.9'],['0.9.8'],['0.9.0']*11):
            with self.subTest(versions=versions),self.assertRaises(ValueError):
                verify_release_sequence(versions)

    def test_only_final_approved_rc_is_accepted(self):
        verify_release_sequence(['0.8.7','0.9.2','0.9.7','0.9.8','1.0.0-rc.1'])
        for bad in (['0.9.8','1.0.0-rc.2'], ['1.0.0-rc.1','1.0.0'], ['0.9.8','1.0.0-rc.1','1.0.0']):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify_release_sequence(bad)

    def test_authentic_legacy_php_uses_temporary_fts_preload(self):
        with tempfile.TemporaryDirectory() as temp:
            work=Path(temp)
            original=work/'historical-signed.zip'
            original.write_bytes(b'never-edit-authentic-release')
            env=os.environ.copy()
            enable_legacy_pgsql_fts_compat(work,env)
            ini=work/'legacy-php-ini'/'zz-ce-forum-fts.ini'
            self.assertTrue(ini.is_file())
            self.assertIn('auto_prepend_file=',ini.read_text())
            self.assertEqual(env['PHP_INI_SCAN_DIR'],':'+str(ini.parent))
            script=work/'probe.php'
            script.write_text('<?php echo class_exists("CajeerEngine\\Forum\\Service\\ForumSearchMaintenance",false)?"preloaded":"missing";')
            result=subprocess.run(['php',str(script)],env=env,text=True,capture_output=True,check=True)
            self.assertEqual(result.stdout,'preloaded')
            self.assertEqual(original.read_bytes(),b'never-edit-authentic-release')

    def test_receipt_uses_real_artifact_hashes_only_after_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            old=Path(temp)/'old.zip';new=Path(temp)/'new.zip'
            old.write_bytes(b'authentic source-dist');new.write_bytes(b'approved target-dist')
            for rollback,failed in ((False,True),(True,False)):
                with self.assertRaises(RuntimeError):
                    chain_receipt(['0.9.8','0.9.9'],[old,new],'b'*40,rollback,failed)
            receipt=chain_receipt(['0.9.8','0.9.9'],[old,new],'b'*40,True,True)
            self.assertEqual(receipt['rollback_to'],'0.9.8')
            self.assertEqual(receipt['steps'][0]['source_sha256'],__import__('hashlib').sha256(old.read_bytes()).hexdigest())
            self.assertNotEqual(receipt['steps'][0]['source_sha256'],receipt['steps'][0]['target_sha256'])
            self.assertEqual(receipt['git_commit'],'b'*40)
            with self.assertRaises(ValueError):
                chain_receipt(['0.9.8','0.9.9'],[old],'b'*40,True,True)
            with self.assertRaisesRegex(ValueError,'Git commit'):
                chain_receipt(['0.9.8','0.9.9'],[old,new],'',True,True)

if __name__=='__main__':unittest.main(verbosity=2)
