<?php
declare(strict_types=1);
namespace CajeerEngine\Observability;

use CajeerEngine\Support\JsonFile;
use CajeerEngine\Update\OperationFiles;

/** Bounded-cardinality, cross-process histograms. SQL observations are batched. */
final class Metrics
{
    private const BUCKETS=[0.005,0.01,0.025,0.05,0.1,0.25,0.5,1,2.5,5,10,30];
    private const KINDS=['http','job','scheduler','database','ai','analytics','integration','redis','security'];
    private static array $pending=[];
    private static bool $shutdownRegistered=false;
    private static ?int $pid=null;
    private const LOCK_BUDGET_NS=50_000_000;
    private const CLI_SHUTDOWN_BUDGET_NS=1_000_000_000;
    public function __construct(private readonly string $root) {}
    public function observe(string $kind,string $operation,string $outcome,float $seconds): void
    {
        $this->buffered($kind,$operation,$outcome,$seconds);$this->flush();
    }
    /** High frequency SQL events coalesce; a killed process may lose the last batch of telemetry, never business data. */
    public function buffered(string $kind,string $operation,string $outcome,float $seconds): void
    {
        self::checkProcess();
        if(!self::$shutdownRegistered){register_shutdown_function(static function(){self::flushOnShutdown();});self::$shutdownRegistered=true;}
        [$key,$row]=$this->sample($kind,$operation,$outcome,$seconds);
        self::$pending[$this->root][$key]=self::combine(self::$pending[$this->root][$key]??null,$row);
        // The label space is allowlisted and each histogram retains at most 12 slots.
        // Do not perform filesystem I/O while a SQL publication transaction holds locks.
    }
    private static function checkProcess(): void
    {
        $pid=getmypid();if(self::$pid!==null&&self::$pid!==$pid){self::$pending=[];}self::$pid=$pid;
    }
    public function flush(): void
    {
        $this->flushUntil(hrtime(true)+self::LOCK_BUDGET_NS);
    }
    private function flushUntil(int $deadline): void
    {
        self::checkProcess();$rows=self::$pending[$this->root]??[];unset(self::$pending[$this->root]);
        if(!$rows)return;
        // Retry only shards that never acquired their lock. A published shard
        // must never be replayed, even if a different shard was contended.
        foreach($this->persist($rows,$deadline) as $key=>$row){
            self::$pending[$this->root][$key]=self::combine(self::$pending[$this->root][$key]??null,$row);
        }
    }
    public static function flushAll(): void{self::checkProcess();foreach(array_keys(self::$pending) as $root)(new self($root))->flush();}
    private static function flushOnShutdown(): void
    {
        self::checkProcess();
        // CLI workers can drain a final batch with a longer, still bounded wait.
        // Web requests retain the existing short shared contention budget.
        $deadline=hrtime(true)+(PHP_SAPI==='cli'?self::CLI_SHUTDOWN_BUDGET_NS:self::LOCK_BUDGET_NS);
        foreach(array_keys(self::$pending) as $root)(new self($root))->flushUntil($deadline);
        if(self::$pending)error_log('CajeerEngine: metrics contention at shutdown; pending samples dropped');
        self::$pending=[];
    }
    private function sample(string $kind,string $operation,string $outcome,float $seconds): array
    {
        if(!in_array($kind,self::KINDS,true))throw new \InvalidArgumentException('Unknown metric kind');
        $operation=$this->operation($kind,$operation);$outcome=in_array($outcome,['1xx','2xx','3xx','4xx','5xx','success','failure','lost','skipped','rate_limited','rejected','hit','miss'],true)?$outcome:'other';
        $seconds=max(0.0,min(86400.0,is_finite($seconds)?$seconds:0.0));
        return [$kind.'|'.$operation.'|'.$outcome,['count'=>1,'sum'=>$seconds,'buckets'=>array_map(static fn($b)=>(int)($seconds<=$b),self::BUCKETS),'recent'=>[intdiv(time(),300)=>[1,$seconds]]]];
    }
    private static function combine(?array $a,array $b): array
    {
        if($a===null)return $b;
        $a['count']+=$b['count'];$a['sum']+=$b['sum'];foreach($b['buckets'] as $i=>$v)$a['buckets'][$i]+=$v;
        $slot=intdiv(time(),300);$recent=$a['recent']??[];
        foreach($b['recent']??[] as $k=>$v){$old=$recent[$k]??[0,0];$recent[$k]=[$old[0]+$v[0],$old[1]+$v[1]];}
        foreach($recent as $k=>$v)if($k<$slot-11||$k>$slot)unset($recent[$k]);
        $a['recent']=$recent;return $a;
    }
    /** Return only samples deferred by lock contention, never committed samples. */
    private function persist(array $rows,int $deadline): array
    {
        if(!is_dir($this->root.'/storage'))return [];
        $groups=[];foreach($rows as $key=>$row)$groups[hexdec(substr(hash('sha256',$key),0,1))][$key]=$row;
        // One contention budget for the entire flush, not one per shard.
        $deferred=[];
        foreach($groups as $shard=>$updates)try {
            $dir=$this->root.'/storage/logs/observability'; OperationFiles::dir($dir,0770);
            $path=$dir.'/metrics-'.$shard.'.json'; $lock=fopen($path.'.lock','c+');
            if(!$lock)throw new \RuntimeException('Metrics lock unavailable');
            try {
                // A stalled metrics writer must not stall publication or HTTP responses.
                while(!flock($lock,LOCK_EX|LOCK_NB,$wouldBlock)){
                    if(!$wouldBlock)throw new \RuntimeException('Metrics lock failed');
                    if(hrtime(true)>=$deadline){$deferred+=$updates;continue 2;}
                    usleep(2000);
                }
                $file=new JsonFile($path);$data=$file->readObject();
                foreach($updates as $key=>$row)$data[$key]=self::combine($data[$key]??null,$row);
                $this->writeSample($path,$data);
            }finally{fclose($lock);}
        }catch(\Throwable){error_log('CajeerEngine: metrics write failed');}
        return $deferred;
    }
    /** Telemetry is best effort, not a recovery ledger. Atomic visibility is
     * required; fsync for every HTTP request is not. Never partially rewrite a shard. */
    private function writeSample(string $path,array $data): void
    {
        $tmp=dirname($path).'/.metrics-'.bin2hex(random_bytes(12));
        $out=fopen($tmp,'xb');if(!$out)throw new \RuntimeException('Metrics temporary file unavailable');
        try{
            $json=json_encode($data,JSON_THROW_ON_ERROR|JSON_UNESCAPED_SLASHES)."\n";
            if(!chmod($tmp,0660)||fwrite($out,$json)!==strlen($json)||!fflush($out))throw new \RuntimeException('Metrics write failed');
            fclose($out);$out=null;
            if(!rename($tmp,$path))throw new \RuntimeException('Metrics publication failed');
        }finally{if(is_resource($out))fclose($out);if(is_file($tmp))unlink($tmp);}
    }
    private function operation(string $kind,string $name): string
    {
        if($kind==='http') {
            static $routes=null; $routes??=array_column(\CajeerEngine\Http\RouteRegistry::all(),2);
            return in_array($name,$routes,true)||in_array($name,['unmatched','bootstrap','maintenance','install','upgrade','health','metrics'],true)?$name:'other';
        }
        $known=match($kind){'job'=>['log.message','search.index_all','webhook.dispatch','webhook.deliver','webhooks.dispatch_pending','forum.notifications.dispatch','forum.mail.dispatch','forum.media.image','forum.media.replica','forum.extensions.dispatch','forum.extensions.cleanup','forum.drafts.cleanup','forum.recycle.purge','forum.attachments.cleanup','forum.spam.cleanup','forum.ai.search.cleanup','forum.analytics.rollup','forum.analytics.cleanup','platform.workflows.run','ai.automation.execute','ai.support.reply','ai.translation.propose','analytics.report_sync','analytics.deliver','worker'], 'scheduler'=>['security.cleanup','tmp.cleanup','queue.cleanup_processed','search.index_published','webhooks.dispatch_pending','runner','observability.export_traces','queue.recover','forum.jobs.dispatch','analytics.sync_reports','ai.automation.dispatch','updates.discover_releases','updates.notifications.dispatch'], 'database'=>['connect','transaction','query','health'], 'ai'=>['openai.responses'], 'analytics'=>['native.rollup','native.record','report.sync'], 'integration'=>['provider.execute','webhook.deliver','outbound.http'], 'redis'=>['connect','queue.command','cache.get','cache.put','cache.forget','ping'], 'security'=>['rate_limit','http_admission','login_admission','access_denied'],default=>[]};
        return in_array($name,$known,true)?$name:(str_starts_with($name,'extension.')?'extension':'other');
    }
    public function snapshot(): array
    {
        $this->flush();$result=[];for($i=0;$i<16;$i++){
            $path=$this->root.'/storage/logs/observability/metrics-'.$i.'.json';
            foreach((new JsonFile($path))->readObject() as $key=>$row)$result[$key]=$row;
        }ksort($result);return $result;
    }
    /** Twelve UTC five-minute buckets, including the current partial bucket. Old installations have no recent history. */
    public function recentSummary(): array
    {
        $now=time();$slot=intdiv($now,300);$components=[];
        foreach(self::KINDS as $kind)$components[$kind]=['count'=>0,'failures'=>0,'rejected'=>0,'sum'=>0.0,'operations'=>[]];
        foreach($this->snapshot() as $key=>$row){
            [$kind,$op,$outcome]=explode('|',$key);if(!isset($components[$kind]))continue;
            $count=0;$sum=0.0;foreach($row['recent']??[] as $k=>$v)if($k>=$slot-11&&$k<=$slot){$count+=$v[0];$sum+=$v[1];}
            if(!$count)continue;
            $failure=in_array($outcome,['5xx','failure','lost','rate_limited','rejected'],true)?$count:0;
            $rejected=in_array($outcome,['4xx','rate_limited','rejected'],true)?$count:0;
            $c=&$components[$kind];$c['count']+=$count;$c['failures']+=$failure;$c['rejected']+=$rejected;$c['sum']+=$sum;
            $o=&$c['operations'][$op];$o??=['count'=>0,'failures'=>0,'rejected'=>0,'sum'=>0.0];$o['count']+=$count;$o['failures']+=$failure;$o['rejected']+=$rejected;$o['sum']+=$sum;unset($o,$c);
        }
        $summarize=static function(array &$r):void{$r['average_ms']=$r['count']?round($r['sum']*1000/$r['count'],2):null;$r['failure_percent']=$r['count']?round(100*$r['failures']/$r['count'],2):null;unset($r['sum']);};
        foreach($components as &$c){$summarize($c);foreach($c['operations'] as &$o)$summarize($o);unset($o);ksort($c['operations']);}unset($c);
        return ['from'=>($slot-11)*300,'until'=>$now,'bucket_seconds'=>300,'components'=>$components];
    }
    private const FORUM_ROUTES = [
        'ssr'=>['forum.home','forum.page','public.home'],
        'search'=>['api.v1.forum.search'],
        'publication'=>['api.v1.forum.createThread','api.v1.forum.reply','api.v1.forum.edit'],
    ];
    private function forumRows(array $rows): array
    {
        $result=[];
        foreach(self::FORUM_ROUTES as $group=>$routes)foreach($rows as $key=>$row){
            [$kind,$route,$outcome]=explode('|',$key);
            if($kind==='http'&&in_array($route,$routes,true))$result[$group][$outcome]=self::combine($result[$group][$outcome]??null,$row);
        }
        return $result;
    }
    public function forumSummary(): array
    {
        $result=[];
        foreach($this->forumRows($this->snapshot()) as $group=>$outcomes){
            $total=null;foreach($outcomes as $row)$total=self::combine($total,$row);
            $result[$group]=['requests'=>$total['count'],'errors_5xx'=>$outcomes['5xx']['count']??0,'average_ms'=>round($total['sum']*1000/$total['count'],2)];
            foreach([50,95,99] as $q){$value=null;foreach(self::BUCKETS as $i=>$bound)if($total['buckets'][$i]>=ceil($total['count']*$q/100)){$value=$bound*1000;break;}$result[$group]['p'.$q.'_bucket_ms']=$value;}
        }
        return $result;
    }
    public function httpSummary(): array
    {
        $count=0;$errors=0;$sum=0.0;$buckets=array_fill(0,count(self::BUCKETS),0);
        foreach($this->snapshot() as $key=>$row){if(!str_starts_with($key,'http|'))continue;$count+=$row['count'];$sum+=$row['sum'];if(str_ends_with($key,'|5xx'))$errors+=$row['count'];foreach($row['buckets'] as $i=>$v)$buckets[$i]+=$v;}
        $p95=null;if($count>0)foreach(self::BUCKETS as $i=>$bound)if($buckets[$i]>=ceil($count*0.95)){$p95=$bound*1000;break;}
        return ['requests'=>$count,'errors_5xx'=>$errors,'average_ms'=>$count?round($sum/$count*1000,2):null,'p95_bucket_ms'=>$p95];
    }
    public function prometheus(): string
    {
        $out=[];$rows=$this->snapshot();
        foreach(self::KINDS as $kind){
            $prefix='cajeer_'.$kind.'_duration_seconds';
            $out[]='# HELP '.$prefix.' Observed '.$kind.' operation duration.';$out[]='# TYPE '.$prefix.' histogram';
            foreach($rows as $key=>$row){[$k,$operation,$status]=explode('|',$key);if($k!==$kind)continue;
                $label='operation="'.$operation.'",outcome="'.$status.'"';
                foreach(self::BUCKETS as $i=>$bound)$out[]=$prefix.'_bucket{'.$label.',le="'.$bound.'"} '.$row['buckets'][$i];
                $out[]=$prefix.'_bucket{'.$label.',le="+Inf"} '.$row['count'];
                $out[]=$prefix.'_sum{'.$label.'} '.sprintf('%.9F',$row['sum']);$out[]=$prefix.'_count{'.$label.'} '.$row['count'];
            }
        }
        $out[]='# TYPE cajeer_http_requests_total counter';
        foreach($rows as $key=>$row){[$k,$operation,$status]=explode('|',$key);if($k==='http')$out[]='cajeer_http_requests_total{route="'.$operation.'",status_class="'.$status.'"} '.$row['count'];}
        $out[]='# TYPE cajeer_forum_request_duration_seconds histogram';
        foreach($this->forumRows($rows) as $group=>$outcomes)foreach($outcomes as $status=>$row){
            $label='operation="'.$group.'",outcome="'.$status.'"';
            foreach(self::BUCKETS as $i=>$bound)$out[]='cajeer_forum_request_duration_seconds_bucket{'.$label.',le="'.$bound.'"} '.$row['buckets'][$i];
            $out[]='cajeer_forum_request_duration_seconds_bucket{'.$label.',le="+Inf"} '.$row['count'];
            $out[]='cajeer_forum_request_duration_seconds_sum{'.$label.'} '.sprintf('%.9F',$row['sum']);
            $out[]='cajeer_forum_request_duration_seconds_count{'.$label.'} '.$row['count'];
        }
        return implode("\n",$out)."\n";
    }
}
