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
    public function exec(string $statement):int|false {$this->events[]=$statement;return 0;}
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
} finally {\CajeerEngine\Backup\RecoveryBundle::cleanup($root);}
