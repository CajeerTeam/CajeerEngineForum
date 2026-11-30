<?php
declare(strict_types=1);
/** Fault injection at transaction boundaries, independent of installed PDO drivers. */
require dirname(__DIR__).'/core/Console/NativeCli.php';
use CajeerEngine\Database\{DatabaseManager,DatabaseUnavailable};
use CajeerEngine\Runtime\ConfigRepository;
use CajeerEngine\Update\OperationFiles as F;
final class TransactionProbe extends PDO {
    public bool $active=false;
    public string $fault='';
    public array $events=[];
    public function __construct() {}
    public static function lost(): PDOException {
        $e=new PDOException('SQLSTATE[HY000]: General error: 7 FATAL: terminating connection due to administrator command');
        $e->errorInfo=['HY000',7,'server closed the connection unexpectedly'];return $e;
    }
    public function inTransaction():bool {return $this->active;}
    public function beginTransaction():bool {$this->events[]='begin';if($this->fault==='begin')throw self::lost();return $this->active=true;}
    public function commit():bool {$this->events[]='commit';if($this->fault==='commit')throw self::lost();$this->active=false;return true;}
    public function rollBack():bool {$this->events[]='rollback';if($this->fault==='rollback')throw self::lost();$this->active=false;return true;}
    public function exec(string $statement):int|false {
        $this->events[]=$statement;
        if($statement==='BEGIN IMMEDIATE'){
            if($this->fault==='busy'){$e=new PDOException('database is locked');$e->errorInfo=['HY000',5,'database is locked'];throw $e;}
            $this->active=true;
        }elseif($statement==='COMMIT'){
            if($this->fault==='commit_busy'){$e=new PDOException('database is locked');$e->errorInfo=['HY000',5,'database is locked'];throw $e;}
            $this->active=false;
        }elseif($statement==='ROLLBACK'){$this->active=false;}
        return 0;
    }
}
function verifyTransaction(bool $ok,string $label):void {if(!$ok)throw new RuntimeException($label);echo "PASS $label\n";}
$root=sys_get_temp_dir().'/ce-transaction-'.bin2hex(random_bytes(8));F::dir($root);
try {
    $db=new DatabaseManager(new ConfigRepository($root));$property=new ReflectionProperty(DatabaseManager::class,'pdo');
    $install=function()use($db,$property):TransactionProbe{$pdo=new TransactionProbe();$property->setValue($db,$pdo);return $pdo;};
    $calls=0;
    foreach(['begin','callback','commit'] as $fault){
        $pdo=$install();$pdo->fault=$fault;$calls=0;
        try{$db->transaction(function()use(&$calls,$fault){++$calls;if($fault==='callback')throw TransactionProbe::lost();return 1;});throw new LogicException('Expected connection loss');}
        catch(DatabaseUnavailable $e){verifyTransaction($e->getPrevious() instanceof PDOException&&$property->getValue($db)===null&&$calls===($fault==='begin'?0:1)&&!in_array('rollback',$pdo->events,true),'lost '.$fault.' invalidates cached connection without retry');}
    }
    $pdo=$install();$original=new PDOException('duplicate key');$original->errorInfo=['23505',7,'duplicate key'];
    try{$db->transaction(fn()=>throw $original);throw new LogicException('Expected constraint error');}catch(PDOException $e){verifyTransaction($e===$original&&$pdo->events===['begin','rollback']&&$property->getValue($db)===$pdo,'constraint error retains original exception and connection');}
    $pdo=$install();$pdo->fault='rollback';
    try{$db->transaction(fn()=>throw $original);throw new LogicException('Expected error');}catch(PDOException $e){verifyTransaction($e===$original&&$property->getValue($db)===null,'failed rollback does not mask original exception');}
    $pdo=$install();$result=$db->transaction(function()use($db){try{$db->transaction(fn()=>throw new LogicException('inner'));}catch(LogicException){}return 42;});
    verifyTransaction($result===42&&$pdo->events===['begin','SAVEPOINT ce_sp_1','ROLLBACK TO SAVEPOINT ce_sp_1','RELEASE SAVEPOINT ce_sp_1','commit'],'nested transaction rolls back only its savepoint');
    $pdo=$install();
    try{$db->transaction(function()use($db){
        try{$db->transaction(fn()=>throw TransactionProbe::lost());}catch(DatabaseUnavailable){}
        try{$db->connection();throw new LogicException('Reconnect inside transaction accepted');}catch(DatabaseUnavailable){}
        return 42;
    });throw new LogicException('Invalidated transaction committed');}catch(DatabaseUnavailable){verifyTransaction($property->getValue($db)===null&&!in_array('commit',$pdo->events,true),'nested connection loss cannot reconnect or commit inside outer transaction');}
    $pdo=$install();$timeout=new PDOException('statement timeout');$timeout->errorInfo=['57014',7,'canceling statement due to statement timeout'];
    try{$db->transaction(fn()=>throw $timeout);throw new LogicException('Expected timeout');}catch(PDOException $e){verifyTransaction($e===$timeout&&$property->getValue($db)===$pdo,'statement timeout is not classified as disconnect');}
    $pdo=$install();verifyTransaction($db->transaction(fn()=>42)===42&&$pdo->events===['begin','commit'],'independent next transaction succeeds');

    $db->config()->set('database.default','sqlite');
    $pdo=$install();verifyTransaction($db->transaction(fn(PDO $p)=>$p->inTransaction())===true&&$pdo->events===['BEGIN IMMEDIATE','COMMIT']&&!$pdo->active,'SQLite writer reservation precedes callback');
    $pdo=$install();verifyTransaction($db->readSnapshot(fn(PDO $p)=>$p->inTransaction())===true&&$pdo->events===['begin','commit'],'SQLite read snapshot does not reserve the writer');
    $pdo=$install();$failure=new LogicException('SQLite rollback probe');
    try{$db->transaction(fn()=>throw $failure);throw new LogicException('Expected rollback');}
    catch(LogicException $e){verifyTransaction($e===$failure&&$pdo->events===['BEGIN IMMEDIATE','ROLLBACK']&&!$pdo->active,'SQLite writer exception rolls back explicitly');}
    $pdo=$install();$db->transaction(function()use($db){try{$db->transaction(fn()=>throw new LogicException('inner'));}catch(LogicException){}});
    $savepoint=substr($pdo->events[1]??'',strlen('SAVEPOINT '));
    verifyTransaction(preg_match('/^ce_sp_[0-9]+$/D',$savepoint)===1&&$pdo->events===['BEGIN IMMEDIATE','SAVEPOINT '.$savepoint,'ROLLBACK TO SAVEPOINT '.$savepoint,'RELEASE SAVEPOINT '.$savepoint,'COMMIT'],'SQLite nested writer preserves the outer reservation and savepoint');
    $pdo=$install();$pdo->fault='busy';$called=false;
    try{$db->transaction(function()use(&$called){$called=true;});throw new LogicException('Expected writer contention');}
    catch(PDOException $e){verifyTransaction(($e->errorInfo[1]??null)===5&&!$called&&!$pdo->active&&$pdo->events===['BEGIN IMMEDIATE'],'SQLite lock timeout does not execute or replay callback');}
    $pdo=$install();$pdo->fault='commit_busy';$calls=0;
    try{$db->transaction(function()use(&$calls){++$calls;});throw new LogicException('Expected busy commit');}
    catch(PDOException $e){verifyTransaction(($e->errorInfo[1]??null)===5&&$calls===1&&!$pdo->active&&$pdo->events===['BEGIN IMMEDIATE','COMMIT','ROLLBACK'],'SQLite busy COMMIT rolls back without replay');}

    // Exercise the real PHP SQLite driver in CI, including independent
    // connections to the same WAL database. The probe above also runs where
    // pdo_sqlite is not installed, but must never stand in for this CI check.
    if(!in_array('sqlite',PDO::getAvailableDrivers(),true)){
        if(in_array('--require-sqlite',$argv,true))throw new RuntimeException('pdo_sqlite is required');
        echo "SKIP real PDO SQLite test: driver unavailable\n";
    }else{
        $cfg=new ConfigRepository($root);
        $cfg->set('database.default','sqlite');
        $cfg->set('database.connections.sqlite',['database'=>$root.'/writers.sqlite','wal'=>true,'busy_timeout_ms'=>50]);
        $first=new DatabaseManager($cfg);$second=new DatabaseManager($cfg);
        $a=$first->connection();$b=$second->connection();
        $a->exec('CREATE TABLE writes (id INTEGER PRIMARY KEY, value TEXT NOT NULL)');
        $a->exec("INSERT INTO writes VALUES (1,'committed')");
        $first->transaction(function(PDO $p)use($first,$second,$b){
            verifyTransaction($p->inTransaction(),'real SQLite recognizes SQL BEGIN IMMEDIATE as active');
            // No write or read has occurred in the first callback yet.
            $called=false;
            try{$second->transaction(function()use(&$called){$called=true;});throw new LogicException('Second writer obtained lock');}
            catch(PDOException $e){verifyTransaction(in_array(((int)($e->errorInfo[1]??0))&255,[5,6],true)&&!$called&&!$b->inTransaction(),'real SQLite reserves writer before callback reads');}
            $p->exec("UPDATE writes SET value='uncommitted' WHERE id=1");
            verifyTransaction($second->readSnapshot(fn(PDO $r)=>$r->query('SELECT value FROM writes WHERE id=1')->fetchColumn())==='committed','real SQLite WAL reader is not blocked by writer');
            try{$first->transaction(function(PDO $n){$n->exec("INSERT INTO writes VALUES (2,'inner')");throw new LogicException('rollback inner');});}
            catch(LogicException $e){if($e->getMessage()!=='rollback inner')throw $e;}
            verifyTransaction($p->inTransaction()&&(int)$p->query('SELECT COUNT(*) FROM writes')->fetchColumn()===1,'real SQLite nested rollback preserves outer transaction');
        });
        verifyTransaction(!$a->inTransaction()&&!$b->inTransaction()&&$b->query('SELECT value FROM writes WHERE id=1')->fetchColumn()==='uncommitted','real SQLite commit visible from independent connection');
        $second->readSnapshot(function(PDO $r)use($first){
            $before=$r->query('SELECT value FROM writes WHERE id=1')->fetchColumn();
            $first->transaction(fn(PDO $w)=>$w->exec("UPDATE writes SET value='next' WHERE id=1"));
            verifyTransaction($r->query('SELECT value FROM writes WHERE id=1')->fetchColumn()===$before,'real SQLite deferred read snapshot remains stable during independent commit');
        });
        try{$first->transaction(function(PDO $w){$w->exec("INSERT INTO writes VALUES (3,'abort')");throw new LogicException('rollback outer');});}
        catch(LogicException $e){if($e->getMessage()!=='rollback outer')throw $e;}
        verifyTransaction(!$a->inTransaction()&&(int)$b->query('SELECT COUNT(*) FROM writes')->fetchColumn()===1&&$b->query('SELECT value FROM writes WHERE id=1')->fetchColumn()==='next','real SQLite rollback preserves committed rows');
        $first->disconnect();$second->disconnect();unset($a,$b);
    }

} finally {\CajeerEngine\Backup\RecoveryBundle::cleanup($root);}
