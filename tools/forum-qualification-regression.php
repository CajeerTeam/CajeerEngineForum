<?php
declare(strict_types=1);
require dirname(__DIR__).'/core/Console/NativeCli.php';
use CajeerEngine\Observability\{Metrics,OperationsMonitor};
use CajeerEngine\Security\RateLimiter;
function check(bool $ok,string $what):void{if(!$ok)throw new RuntimeException($what);echo "PASS $what\n";}
$root=sys_get_temp_dir().'/ce-qualification-'.bin2hex(random_bytes(8));mkdir($root.'/storage/app',0700,true);mkdir($root.'/storage/logs',0700,true);mkdir($root.'/storage/cache',0700,true);
try{
    $m=new Metrics($root);$m->observe('http','forum.home','2xx',.02);
    $key='http|forum.home|2xx';
    $path=$root.'/storage/logs/observability/metrics-'.hexdec(substr(hash('sha256',$key),0,1)).'.json';
    $persisted=static function()use($path,$key):array{return (new \CajeerEngine\Support\JsonFile($path))->readObject()[$key];};
    check($persisted()['count']===1,'initial telemetry sample persisted');
    $lock=fopen($path.'.lock','c+');
    if(!$lock)throw new RuntimeException('Cannot open telemetry shard lock');
    try{
        check(flock($lock,LOCK_EX|LOCK_NB),'hold actual telemetry shard lock');
        $start=hrtime(true);$m->observe('http','forum.home','2xx',.03);$ms=(hrtime(true)-$start)/1e6;
        check($ms<600,'telemetry contention bounded to <600ms');
        check($persisted()['count']===1,'contended sample not published while shard is locked');
    }finally{flock($lock,LOCK_UN);fclose($lock);}
    $m->observe('http','forum.home','2xx',.04);
    $summary=$m->forumSummary()['ssr'];$row=$persisted();
    check($summary['requests']===3&&$summary['errors_5xx']===0&&abs($summary['average_ms']-30.0)<1e-8,'successful telemetry resumes and retains deferred sample');
    check($row['count']===3&&abs($row['sum']-.09)<1e-8&&$row['buckets'][2]===1&&$row['buckets'][3]===3&&end($row['buckets'])===3,'deferred telemetry preserves histogram counts and duration');
    $m->flush();$m->flush();
    check($persisted()===$row&&$m->forumSummary()['ssr']['requests']===3,'repeated flush never duplicates recovered telemetry');
    putenv('RATE_LIMIT_DRIVER=redis');putenv('REDIS_HOST=127.0.0.1');putenv('REDIS_PORT=1');putenv('REDIS_TIMEOUT_SECONDS=0.05');
    $hit=(new RateLimiter($root))->hit('global','test',100,60);check(!$hit['allowed']&&($hit['unavailable']??false),'Redis outage distinguished from exhausted quota and fails closed');
    $ready=(new OperationsMonitor($root))->readiness();check(!$ready['checks']['redis_required']&&!$ready['ok'],'mandatory Redis dependency blocks readiness');
    if (is_file(dirname(__DIR__).'/vendor/autoload.php')) {
        require_once dirname(__DIR__).'/vendor/autoload.php';
        $config=new \CajeerEngine\Runtime\ConfigRepository($root);
        $mw=new \CajeerEngine\Http\Middleware\RateLimitMiddleware($config,new RateLimiter($root));
        $req=\Symfony\Component\HttpFoundation\Request::create('/api/v1/forum/search');
        $response=$mw->process($req,static fn()=>throw new RuntimeException('Must not admit request during limiter outage'));
        check($response->getStatusCode()===503 && json_decode($response->getContent(),true)['error']['code']==='rate_limit_unavailable','HTTP admission returns retryable 503 during Redis outage');
    }
    putenv('RATE_LIMIT_DRIVER=file');putenv('QUEUE_DRIVER=file');$hit=(new RateLimiter($root))->hit('global','test',1,60);check($hit['allowed'],'file limiter normal');$hit=(new RateLimiter($root))->hit('global','test',1,60);check(!$hit['allowed']&&!($hit['unavailable']??false),'quota exhaustion remains distinct');
}finally{foreach(new RecursiveIteratorIterator(new RecursiveDirectoryIterator($root,FilesystemIterator::SKIP_DOTS),RecursiveIteratorIterator::CHILD_FIRST) as $e){$e->isDir()?rmdir($e->getPathname()):unlink($e->getPathname());}rmdir($root);}
