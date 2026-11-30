<?php
/** Real ZIP, Ed25519, SQLite data and file recovery tests. A synthetic dist is used only for failure injection. */
declare(strict_types=1);
use CajeerEngine\Admin\AdminAssetPublisher;
use CajeerEngine\Backup\BackupManager;
use CajeerEngine\Backup\DatabaseBackup;
use CajeerEngine\Release\ReleaseBuilder;
use CajeerEngine\Release\ReleaseDependencyInventory;
use CajeerEngine\Runtime\ConfigRepository;
use CajeerEngine\Update\OperationFiles as F;
use CajeerEngine\Update\OperationLock;
use CajeerEngine\Update\ReleaseSignature;
use CajeerEngine\Update\ReleaseTrust;
use CajeerEngine\Update\UpdateManager;
$root=dirname(__DIR__);
spl_autoload_register(static function(string $class)use($root):void { if (str_starts_with($class,'CajeerEngine\\')) { $p=$root.'/core/'.str_replace('\\','/',substr($class,13)).'.php'; if(is_file($p))require $p; } });
function check(bool $v,string $s):void { if(!$v)throw new RuntimeException($s); echo "PASS $s\n"; }
function reject(callable $f,string $s,?string $reason=null):void { try{$f();}catch(Throwable $e){if($reason!==null&&!str_contains($e->getMessage(),$reason))throw new RuntimeException('Unexpected rejection: '.$s,0,$e);check(true,$s);return;}throw new RuntimeException('Not rejected: '.$s); }
function clean(string $p):void { if(!is_dir($p))return;foreach(new RecursiveIteratorIterator(new RecursiveDirectoryIterator($p,FilesystemIterator::SKIP_DOTS),RecursiveIteratorIterator::CHILD_FIRST)as $i){if($i->isDir()&&!$i->isLink())rmdir($i->getPathname());else unlink($i->getPathname());}rmdir($p); }
function sql(string $db,string $sql,bool $query=false):string {
    if(in_array('sqlite',PDO::getAvailableDrivers(),true)) { $p=new PDO('sqlite:'.$db,null,null,[PDO::ATTR_ERRMODE=>PDO::ERRMODE_EXCEPTION]); return $query?(string)$p->query($sql)->fetchColumn():(string)$p->exec($sql); }
    $python=getenv('BACKUP_SQLITE_PYTHON')?:''; if(!$python)throw new RuntimeException('SQLite regression needs pdo_sqlite or BACKUP_SQLITE_PYTHON');
    $tmp=tempnam(sys_get_temp_dir(),'ce-sql-');
    try { DatabaseBackup::run([$python,'-I','-c','import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); q=c.execute(sys.argv[2]) if sys.argv[3]=="1" else c.executescript(sys.argv[2]); print(q.fetchone()[0] if sys.argv[3]=="1" else "ok"); c.commit(); c.close()',$db,$sql,$query?'1':'0'],[],$tmp);return trim((string)file_get_contents($tmp)); } finally {unlink($tmp);}
}
// A synthetic release must satisfy the same asset identity and integrity checks
// as a real release. Only the extracted temporary fixture is modified.
function fixtureEdition(string $target,string $from,string $to):void {
    $release=F::read($target.'/release.json');
    if($release['edition_version']!==$from)throw new RuntimeException('Unexpected fixture release version');
    $release['edition_version']=$to;F::json($target.'/release.json',$release,0644);
    check(!(new AdminAssetPublisher($target))->manifest()['ready'],'stale edition assets rejected for '.$to);
    foreach(['admin/static','public/admin'] as $base){
        foreach(['index.html'=>['/admin/assets/admin-app.css?v='.$from.'"'=>'/admin/assets/admin-app.css?v='.$to.'"','/admin/assets/admin-app.js?v='.$from.'"'=>'/admin/assets/admin-app.js?v='.$to.'"'],
            'assets/admin-app.js'=>["const FORUM_EDITION = '".$from."'"=>"const FORUM_EDITION = '".$to."'"]] as $file=>$replacements){
            $path=$target.'/'.$base.'/'.$file;$contents=file_get_contents($path);
            foreach($replacements as $old=>$new){
                $contents=str_replace($old,$new,$contents,$count);
                if($count!==1)throw new RuntimeException('Unexpected fixture asset identity: '.$base.'/'.$file);
            }
            F::write($path,$contents,0644);
        }
    }
    $publisher=new AdminAssetPublisher($target);
    check($publisher->manifest(true)['ready']&&$publisher->manifest()['ready'],'versioned fixture assets and manifest verified for '.$to);
}
$work=sys_get_temp_dir().'/ce-update-test-'.bin2hex(random_bytes(8));mkdir($work,0700);
try {
    if(!in_array('sqlite',PDO::getAvailableDrivers(),true)&&!getenv('BACKUP_SQLITE_PYTHON')) { foreach(['/usr/local/bin/python3','/usr/bin/python3']as $p)if(is_executable($p)){putenv('BACKUP_SQLITE_PYTHON='.$p);break;} }
    putenv('DB_DRIVER=sqlite');putenv('SQLITE_DATABASE=storage/database/cajeer.sqlite');putenv('STORAGE_DRIVER=local');putenv('STORAGE_LOCAL_PATH=storage/app');putenv('QUEUE_DRIVER=file');putenv('CACHE_DRIVER=file');putenv('RATE_LIMIT_DRIVER=file');putenv('FORUM_CACHE_ENABLED=false');
    ReleaseSignature::generate($work.'/secret.key',$work.'/public.key');ReleaseSignature::generate($work.'/other.key',$work.'/other.pub');
    F::write($work.'/backup.key',base64_encode(random_bytes(32))."\n");putenv('UPDATE_TRUSTED_PUBLIC_KEY_FILE='.$work.'/public.key');putenv('BACKUP_KEY_FILE='.$work.'/backup.key');
    $source=(new ReleaseBuilder($root))->build(false,'source',$work.'/source');
    $sig=ReleaseSignature::sign($source['target'],$work.'/secret.key');check($sig['ok'],'physical source ZIP signed');
    check(ReleaseSignature::verify($source['target'],$source['target'].'.sig',$work.'/public.key')['sha256']===$source['sha256'],'trusted Ed25519 signature');
    reject(fn()=>ReleaseSignature::verify($source['target'],$source['target'].'.sig',$work.'/other.pub'),'wrong publisher rejected');
    reject(fn()=>ReleaseSignature::verify($source['target'],$source['target'].'.sig',$work.'/public.key',str_repeat('0',64)),'wrong external digest rejected');
    copy($source['target'],$work.'/tampered.zip');copy($source['target'].'.sig',$work.'/tampered.zip.sig');file_put_contents($work.'/tampered.zip','x',FILE_APPEND);
    reject(fn()=>ReleaseSignature::verify($work.'/tampered.zip',$work.'/tampered.zip.sig',$work.'/public.key'),'tampered ZIP rejected before extraction');
    $old=$work.'/old';(new PharData($source['target']))->extractTo($old);$old.='/cajeerengine';
    $config=new ConfigRepository($old);$manager=new UpdateManager($old,$config);
    check($manager->verifyPackage($source['target'],$source['sha256'])['ok'],'signed release inventory and checksums verified');
    reject(fn()=>$manager->apply(['package'=>$source['target'],'no_backup'=>true]),'backup cannot be bypassed','Safety steps cannot be disabled: no_backup');
    $shared=OperationLock::acquire($old,false);reject(fn()=>OperationLock::acquire($old,true),'active HTTP lease blocks exclusive update');OperationLock::release($shared);
    $ex=OperationLock::acquire($old,true);reject(fn()=>OperationLock::acquire($old,false),'exclusive update blocks HTTP/worker lease');OperationLock::release($ex);
    $childPath=$work.'/child.lock';$ch=OperationLock::childGuard($childPath);reject(fn()=>OperationLock::childGuard($childPath),'orphan subprocess lease blocks recovery');OperationLock::release($ch);
    // Create an actual SQLite database, with WAL mode and persisted data, and a real file tree.
    $db=$old.'/storage/database/cajeer.sqlite';$config->set('database.connections.sqlite.database',$db);sql($db,'PRAGMA journal_mode=WAL; CREATE TABLE example(id INTEGER PRIMARY KEY, value TEXT); INSERT INTO example VALUES(1,"before");');
    F::write($old.'/.env',"DB_DRIVER=sqlite\nSQLITE_DATABASE=storage/database/cajeer.sqlite\nAPP_KEY=secret-example\n",0640);
    F::write($old.'/storage/app/installed.lock','{}');F::write($old.'/storage/app/content/test.json','{"value":"before"}');F::write($old.'/public/uploads/test.txt','before',0644);
    F::write($old.'/storage/queue/job.json','{"pending":true}');
    reject(fn()=>$manager->apply(['package'=>$source['target'],'force'=>true]),'source cannot be applied even with force','Only Forum Edition dist can be applied');
    // Synthetic test postcheck: the actual updater invokes this in a new process. No fake production dependencies are shipped.
    $fixtureCheck=<<<'CODE'
<?php
if (($argv[1]??'')==='migrate') {
    $db=dirname(__DIR__).'/storage/database/cajeer.sqlite';
    if (in_array('sqlite',PDO::getAvailableDrivers(),true)) { $pdo=new PDO('sqlite:'.$db); $pdo->exec("UPDATE example SET value='after'"); }
    else { $py=getenv('BACKUP_SQLITE_PYTHON'); $p=proc_open([$py,'-I','-c',"import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute(\"UPDATE example SET value='after'\"); c.commit()",$db],[0=>['file','/dev/null','r'],1=>['file','/dev/null','w'],2=>['file','/dev/null','w']],$pipes); if(proc_close($p)!==0)exit(8); }
    file_put_contents(dirname(__DIR__).'/storage/app/content/test.json','{"value":"after"}');
    if (is_file(dirname(__DIR__).'/core/fail-update.php')) exit(9);
}
exit(0);
CODE;
    F::write($old.'/tools/update-postcheck.php',$fixtureCheck,0644);
    $b=new BackupManager($old,new ConfigRepository($old));$backup=$b->create();check($backup['ok']&&$b->verify($backup['id'])['ok'],'actual SQLite and file backup verified');
    $bdir=$backup['target'];check(!str_contains(file_get_contents($bdir.'/environment.enc'),'secret-example')&&!is_file($bdir.'/files/.env'),'environment encrypted');
    $mf=file_get_contents($bdir.'/manifest.json');file_put_contents($bdir.'/manifest.json',$mf."\n");reject(fn()=>$b->verify($backup['id']),'backup manifest MAC detects tampering');file_put_contents($bdir.'/manifest.json',$mf);
    $data=$bdir.'/files/storage/app/content/test.json';$original=file_get_contents($data);file_put_contents($data,'corrupt');reject(fn()=>$b->verify($backup['id']),'backup file checksum detects corruption');file_put_contents($data,$original);
    sql($db,"UPDATE example SET value='changed'; CREATE TABLE extra(x);" );F::write($old.'/storage/app/content/test.json','changed');F::write($old.'/public/uploads/new.txt','new');F::remove($old.'/storage/queue/job.json');
    check($b->restore($backup['id'])['ok'],'standalone restore completes');check(sql($db,'SELECT value FROM example',true)==='before'&&sql($db,"SELECT count(*) FROM sqlite_master WHERE name='extra'",true)==='0','database contents and schema restored');check(file_get_contents($old.'/storage/app/content/test.json')===$original&&!is_file($old.'/public/uploads/new.txt')&&is_file($old.'/storage/queue/job.json'),'files restored, new files removed, queue restored');check((fileperms($old.'/.env')&0777)===0640,'environment permissions restored');
    check($manager->maintenanceState()['enabled'],'standalone restore leaves maintenance enabled');$manager->disableMaintenance();
    // Synthetic dist only for testing transactional mechanics without requiring Composer packages in this environment.
    $identity=new CajeerEngine\Forum\ForumVersion($old);$oldVersion=$identity->current();$upstreamVersion=$identity->upstream();$versionParts=explode('.',$oldVersion);$nextVersion=$versionParts[0].'.'.$versionParts[1].'.'.((int)$versionParts[2]+1);$failureVersion=$versionParts[0].'.'.$versionParts[1].'.'.((int)$versionParts[2]+2);
    $target=$work.'/target';(new PharData($source['target']))->extractTo($target);$target.='/cajeerengine';
    fixtureEdition($target,$oldVersion,$nextVersion);
    // Real inventory verification is exercised; these are intentionally test-only stub package files.
    $pkg=['name'=>'fixture/only','version'=>'1.0.0','type'=>'library','dist'=>['reference'=>'test']];
    F::json($target.'/composer.lock',['packages'=>[$pkg]],0644);F::json($target.'/vendor/composer/installed.json',['packages'=>[$pkg],'dev'=>false],0644);
    foreach(ReleaseDependencyInventory::AUTOLOAD_FILES as $p)if(!is_file($target.'/'.$p))F::write($target.'/'.$p,"<?php // test fixture only\n",0644);
    F::json($target.'/vendor/fixture/only/composer.json',['name'=>'fixture/only'],0644);
    F::write($target.'/tools/update-postcheck.php',$fixtureCheck,0644);F::write($target.'/core/new-update.php',"<?php // test only\n",0644);
    F::write($old.'/vendor/old-package/obsolete.php','<?php // old',0644);
    $dist=(new ReleaseBuilder($target))->build(false,'dist',$work.'/target-release');ReleaseSignature::sign($dist['target'],$work.'/secret.key');
    reject(fn()=>$manager->apply(['package'=>$dist['target'],'version'=>'9.9.9','dry_run'=>true]),'approved target version must match signed dist','Approved target version differs from signed package');
    $historyBefore=$manager->history()['items'];
    $dry=$manager->apply(['package'=>$dist['target'],'dry_run'=>true]);check($dry['ok']&&in_array('core/new-update.php',$dry['copy_plan']['files'],true),'signed dist physical staging dry-run');check(!is_file($old.'/core/new-update.php'),'dry-run does not modify live code');
    check(!is_dir($old.'/storage/app/updates/transactions/'.$dry['id'])&&$manager->history()['items']===$historyBefore,'dry-run removes stage and does not create transaction history');
    check($dry['preflight']['space']['backup_estimate_bytes']>0,'preflight estimates real recovery inventory');
    $stage=$manager->publish($dist['target']);
    reject(fn()=>$manager->request('apply',['package'=>$stage['id'],'sha256'=>str_repeat('0',64),'confirm'=>true],'admin-test'),'web request bound to exact staged digest','Select the exact newer staged artifact and digest');
    $request=$manager->request('apply',['package'=>$stage['id'],'sha256'=>$stage['sha256'],'confirm'=>true],'admin-test');
    $applied=$manager->runRequest($request['id']);check($manager->history()['items'][0]['state']==='committed','durable update history records commit');check($applied['ok']&&(new CajeerEngine\Forum\ForumVersion($old))->current()===$nextVersion && trim(file_get_contents($old.'/VERSION'))===$upstreamVersion,'queued signed update commits');check(sql($db,'SELECT value FROM example',true)==='after'&&is_file($old.'/core/new-update.php')&&!is_file($old.'/vendor/old-package/obsolete.php'),'update changes data/code and removes stale vendor');
    reject(fn()=>$manager->rollback(),'committed rollback requires confirmation');$rollback=$manager->rollback(null,true);check($manager->history()['items'][0]['state']==='rolled_back','durable update history records rollback');check($rollback['ok']&&(new CajeerEngine\Forum\ForumVersion($old))->current()===$oldVersion && trim(file_get_contents($old.'/VERSION'))===$upstreamVersion,'committed rollback restores release');check(sql($db,'SELECT value FROM example',true)==='before'&&!is_file($old.'/core/new-update.php')&&is_file($old.'/vendor/old-package/obsolete.php'),'rollback restores DB and deleted files, removes additions');
    // A changed package must use a distinct release identity; never bypass the immutable digest pin.
    $pinPath=$old.'/storage/app/updates/trust-pins/'.hash('sha256',$nextVersion).'.json';
    check(F::read($pinPath)['sha256']===$dist['sha256'],'rollback preserves the authenticated release pin');
    fixtureEdition($target,$nextVersion,$failureVersion);
    F::write($target.'/core/fail-update.php','<?php // failure injection',0644);$bad=(new ReleaseBuilder($target))->build(false,'dist',$work.'/failed-release');ReleaseSignature::sign($bad['target'],$work.'/secret.key');
    $failed=$manager->apply(['package'=>$bad['target']]);check(!$failed['ok']&&$failed['state']==='rolled_back','failed postcheck triggers automatic recovery');check(F::read($pinPath)['sha256']===$dist['sha256']&&F::read($old.'/storage/app/updates/trust-pins/'.hash('sha256',$failureVersion).'.json')['sha256']===$bad['sha256'],'both release digest pins survive rollback');check(sql($db,'SELECT value FROM example',true)==='before'&&!is_file($old.'/core/fail-update.php')&&!OperationLock::maintenance($old),'automatic recovery restores DB/files and reopens only after verify');
    $backupRequest=$manager->request('backup',['confirm'=>true],'admin-test');check($manager->runRequest($backupRequest['id'])['ok'],'operator runs queued backup request');
    // A stale active pointer must not override a durable terminal decision.
    $tx=$old.'/storage/app/updates/transactions/'.$failed['id'];
    $journal=F::read($tx.'/journal.json');
    $activePath=$old.'/storage/app/updates/active.json';
    check($journal['recovery_protocol']===2&&$journal['state']==='rolled_back'&&$journal['restored']===true,'durable rollback already completed');
    $interrupted=array_replace($journal,['state'=>'migrating','mutation_started'=>true,'restored'=>false]);
    F::json($activePath,$interrupted);
    sql($db,"UPDATE example SET value='after-rollback'");
    $reconciled=$manager->rollback(null,false,$journal['id']);
    check($reconciled['ok']&&$reconciled['state']==='rolled_back'&&($reconciled['reconciled']??false)&&!OperationLock::active($old)&&sql($db,'SELECT value FROM example',true)==='after-rollback','stale active pointer reconciles without destroying post-rollback writes');
    // Simulate process death before rollback: BOTH durable records must represent
    // an interrupted mutation, not a finished transaction with a stale pointer.
    // The real authenticated pre-update backup and independent launcher are reused
    // only in this disposable fixture. Never rewrite a production terminal journal.
    F::json($tx.'/journal.json',$interrupted);
    F::json($activePath,$interrupted);
    $manager->enableMaintenance('Simulated interrupted update');
    F::write($old.'/core/new-update.php','<?php // interrupted',0644);
    sql($db,"UPDATE example SET value='interrupted'");
    check(CajeerEngine\Update\RecoveryJournal::active($old)['state']==='migrating'&&OperationLock::maintenance($old),'interrupted durable journal requires recovery');
    reject(fn()=>$manager->disableMaintenance(),'active recovery cannot be reopened');
    $child=OperationLock::childGuard($tx.'/'.$interrupted['child_lock']);
    try { reject(fn()=>$manager->rollback(),'recovery refuses while orphan child holds lease','An update subprocess is still running'); }
    finally { OperationLock::release($child); }
    $snapshot=$old.'/storage/app/backups/production/'.$interrupted['backup'].'/files/core/Update/UpdateManager.php';
    $originalCode=file_get_contents($snapshot); file_put_contents($snapshot,'<?php throw new RuntimeException("tampered");');
    try { reject(fn()=>DatabaseBackup::run([PHP_BINARY,$tx.'/recover.php']),'emergency launcher rejects altered recovery code before execution','Recovery snapshot checksum mismatch: core/Update/UpdateManager.php'); }
    finally { file_put_contents($snapshot,$originalCode); }
    check(OperationLock::active($old)&&sql($db,'SELECT value FROM example',true)==='interrupted'&&is_file($old.'/core/new-update.php'),'rejected recovery leaves live data unchanged and gate closed');
    F::write($old.'/core/Update/UpdateManager.php','<?php // interrupted PHP replacement',0644);
    $recoveryOutput=$work.'/emergency-recovery.json';
    DatabaseBackup::run([PHP_BINARY,$tx.'/recover.php'],[],$recoveryOutput);
    $emergency=F::read($recoveryOutput);$finalJournal=F::read($tx.'/journal.json');
    check($emergency['ok']&&$emergency['state']==='rolled_back'&&$emergency['id']===$interrupted['id']&&empty($emergency['reconciled'])&&$finalJournal['state']==='rolled_back'&&$finalJournal['restored']===true,'emergency launcher performs actual recovery rather than terminal reconciliation');
    check(sql($db,'SELECT value FROM example',true)==='before'&&!is_file($old.'/core/new-update.php')&&str_contains(file_get_contents($old.'/core/Update/UpdateManager.php'),'final class UpdateManager')&&!OperationLock::active($old)&&!OperationLock::maintenance($old),'emergency launcher restores prior code and DB without live updater');
    echo "Update regression passed (SQLite; synthetic dist only for failure-injection, not CMS E2E)\n";
}finally{clean($work);}
