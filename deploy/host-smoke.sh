#!/usr/bin/env bash
# Destructive integration gate: run ONLY on a disposable Linux/systemd host as root.
set -euo pipefail
[[ $EUID == 0 && ${CE_DEPLOY_DISPOSABLE:-} == yes ]] || { echo 'Disposable root host required'; exit 1; }
artifact=$(realpath "${1:?current dist ZIP required}")
# An authentic earlier dist is mandatory for update certification. Both
# packages are re-signed by the disposable operator key; neither is relabelled.
baseline=$(realpath "${2:?authentic historical dist ZIP required}")
[[ -f "$artifact" && -f "$baseline" && "$baseline" != "$artifact" ]] || { echo 'Two distinct release artifacts required' >&2; exit 1; }
source=$(cd "$(dirname "$0")/.." && pwd)
# Hosted runners may grant write access to /opt. Never use such a parent
# for a signed deployment candidate or the trusted operator tools.
work=/var/lib/ce-deploy-smoke
for p in /srv/cajeerengine /etc/cajeerengine-deploy /var/lib/cajeerengine-deploy "$work"; do [[ ! -e $p && ! -L $p ]] || { echo "Existing path: $p"; exit 1; }; done
# Use exactly the production path guard before creating any smoke workspace.
python3 - "$source/deploy" "$work" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from production import root_controlled_parents
root_controlled_parents(Path(sys.argv[2]))
PY
umask 022
mkdir -m 0755 "$work"
trap 'systemctl stop cajeerengine-scheduler.timer cajeerengine-scheduler.service cajeerengine-worker.service cajeerengine-php.service 2>/dev/null || true; if [[ ${CE_DEPLOY_KEEP:-} != yes ]]; then rm -rf /srv/cajeerengine /etc/cajeerengine-deploy /var/lib/cajeerengine-deploy "$work"; rm -f /etc/nginx/conf.d/cajeerengine.conf /etc/systemd/system/cajeerengine-{php,worker,scheduler}.service /etc/systemd/system/cajeerengine-scheduler.timer; systemctl daemon-reload; systemctl reload nginx 2>/dev/null || true; fi' EXIT
mkdir "$work/tool" "$work/inbox"
cp -a "$source/deploy" "$source/core" "$work/tool/"
chown -R root:root "$work"; chmod -R go-w "$work"
getent passwd cajeerengine >/dev/null || useradd --system --gid www-data --home-dir /var/lib/cajeerengine-runtime --shell /usr/sbin/nologin cajeerengine
mkdir -p /etc/cajeerengine-deploy/tls
chmod 0700 /etc/cajeerengine-deploy/tls
# CI test credentials are disposable only. PostgreSQL role owns only its dedicated DB.
# As in the disposable Compose profile, discovery is tested separately with
# deterministic transports; a live GitHub outage must not gate this host test.
export PGPASSWORD=${CE_DB_PASSWORD:?Postgres CI administrator password required}
psql -h 127.0.0.1 -U "${CE_DB_USER:?}" -d postgres -v ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE ce_deploy_smoke LOGIN CREATEDB PASSWORD 'DeploySmokeDbPassword_92X';
CREATE DATABASE ce_deploy_smoke OWNER ce_deploy_smoke;
SQL
unset PGPASSWORD
cat >/etc/cajeerengine-deploy/site.json <<'JSON'
{"domain":"deploy.example.invalid","db_host":"127.0.0.1","db_port":5432,"db_name":"ce_deploy_smoke","db_user":"ce_deploy_smoke","db_sslmode":"disable","admin_email":"deploy@example.invalid","update_auto_check_enabled":false}
JSON
(umask 077; printf '%s\n' '{"db_password":"DeploySmokeDbPassword_92X","admin_password":"DeploySmokeAdmin-9X!"}' >/etc/cajeerengine-deploy/install-secrets.json)
openssl req -x509 -nodes -newkey rsa:2048 -days 3 -subj '/CN=deploy.example.invalid' -addext 'subjectAltName=DNS:deploy.example.invalid' -keyout /etc/cajeerengine-deploy/tls/privkey.pem -out /etc/cajeerengine-deploy/tls/fullchain.pem >/dev/null 2>&1
chmod 0600 /etc/cajeerengine-deploy/tls/privkey.pem
php "$source/bin/cajeer" release:keygen --secret-key="$work/sign.key" --public-key=/etc/cajeerengine-deploy/release.pub >/dev/null
php "$source/bin/cajeer" backup:keygen --key=/etc/cajeerengine-deploy/backup.key >/dev/null
chown cajeerengine:www-data /etc/cajeerengine-deploy/backup.key
old=$(unzip -p "$baseline" cajeerengine/release.json | php -r 'echo json_decode(stream_get_contents(STDIN),true,512,JSON_THROW_ON_ERROR)["edition_version"];')
target=$(unzip -p "$artifact" cajeerengine/release.json | php -r 'echo json_decode(stream_get_contents(STDIN),true,512,JSON_THROW_ON_ERROR)["edition_version"];')
python3 - "$old" "$target" <<'PYVALID'
import sys
parts=[tuple(map(int,x.split('-')[0].split('.'))) for x in sys.argv[1:]]
if sys.argv[2].endswith('-rc.1') and sys.argv[2] != '1.0.0-rc.1': raise SystemExit('Unknown prerelease')
if not parts[0]<parts[1]: raise SystemExit('Expected authentic increasing release identities')
PYVALID
upstream=$(cat "$source/VERSION")
cp "$baseline" "$work/inbox/original.zip"; chmod 0644 "$work/inbox/original.zip"
php "$source/bin/cajeer" release:sign --package="$work/inbox/original.zip" --secret-key="$work/sign.key" >/dev/null
sha=$(sha256sum "$work/inbox/original.zip" | cut -d' ' -f1)
deploy=(python3 "$work/tool/deploy/production.py")
# Verify the disposable policy from the actual installed application. The
# separate discovery regression still exercises the enabled scheduler task.
assert_discovery_disabled() {
  runuser -u cajeerengine -g www-data -- /usr/bin/php8.4 -r '
    $root=$argv[1]; require $root."/vendor/autoload.php";
    (new \Symfony\Component\Dotenv\Dotenv())->usePutenv()->loadEnv($root."/.env");
    $config=new \CajeerEngine\Runtime\ConfigRepository($root);
    exit(getenv("UPDATE_AUTO_CHECK_ENABLED")==="false" && !(new \CajeerEngine\Update\AutomaticReleaseDiscovery($config))->enabled()?0:1);
  ' /srv/cajeerengine/app
}
"${deploy[@]}" deploy "$work/inbox/original.zip" --sha256="$sha" --version="$old" --dry-run
[[ ! -e /srv/cajeerengine/app && ! -e /var/lib/cajeerengine-deploy/maintenance ]]
"${deploy[@]}" deploy "$work/inbox/original.zip" --sha256="$sha" --version="$old"
assert_discovery_disabled
"${deploy[@]}" verify --ca /etc/cajeerengine-deploy/tls/fullchain.pem
http() { curl --noproxy '*' --silent --show-error --fail --resolve deploy.example.invalid:443:127.0.0.1 --cacert /etc/cajeerengine-deploy/tls/fullchain.pem "https://deploy.example.invalid$1" "${@:2}"; }
http /health/ready | grep -q 'ready'
http /admin/ | grep -q admin-app.js
http /forum | grep 'data-rendered="true"' >/dev/null
http /api/v1/forum | php -r '$j=json_decode(stream_get_contents(STDIN),true,512,JSON_THROW_ON_ERROR);exit(is_array($j["data"]["boards"]??null)?0:1);'
# The disposable host uses a high global quota for the throughput profile; auth quota remains bounded.
# The candidate itself is unchanged; production defaults are not raised.
runuser -u cajeerengine -g www-data -- /usr/bin/php8.4 -r 'require $argv[1]."/vendor/autoload.php"; (new \CajeerEngine\Support\EnvironmentFile($argv[1]."/.env"))->setMany(["RATE_LIMIT_GLOBAL"=>"10000","RATE_LIMIT_FORUM_SEARCH"=>"10000","RATE_LIMIT_AUTH"=>"20","RATE_LIMIT_WINDOW_SECONDS"=>"600"]);' /srv/cajeerengine/app
systemctl restart cajeerengine-php.service
for _ in $(seq 1 40); do
  if http /health/ready >/dev/null 2>&1; then break; fi
  sleep 0.25
done
http /health/ready | grep -q ready
login=$(http /api/v1/auth/login -H 'Content-Type: application/json' -d '{"email":"deploy@example.invalid","password":"DeploySmokeAdmin-9X!"}')
token=$(php -r '$j=json_decode(stream_get_contents(STDIN),true,512,JSON_THROW_ON_ERROR); echo $j["data"]["access_token"]??"";' <<<"$login")
[[ -n $token ]]
http /api/v1/admin/dashboard -H "Authorization: Bearer $token" >/dev/null
http "/api/v1/forum/acp?view=overview" -H "Authorization: Bearer $token" >/dev/null
# Run each destructive acceptance with a separate report and client IP. The
# baseline auth-throttle test must not exhaust the candidate test's quota.
python3 "$source/tools/production-acceptance.py" --artifact "$baseline" --version "$old" \
  --ca /etc/cajeerengine-deploy/tls/fullchain.pem --domain deploy.example.invalid \
  --secrets /etc/cajeerengine-deploy/install-secrets.json --email deploy@example.invalid \
  --soak-seconds 60 --source-ip 127.0.0.2 --report "$work/baseline-production-acceptance.json"
"${deploy[@]}" deploy "$work/inbox/original.zip" --sha256="$sha" --version="$old"
# Corrupted input must not gate or change the existing website.
cp "$work/inbox/original.zip" "$work/inbox/tampered.zip"; cp "$work/inbox/original.zip.sig" "$work/inbox/tampered.zip.sig"
printf 'tamper' >> "$work/inbox/tampered.zip"
if "${deploy[@]}" deploy "$work/inbox/tampered.zip" --sha256="$sha" --version="$old"; then exit 1; fi
http /health/ready | grep -q ready
# Actual supported historical -> current signed upgrade, with the real
# systemd/FPM/PostgreSQL operator and pre-existing authenticated admin session.
cp "$artifact" "$work/inbox/current.zip"
chmod 0644 "$work/inbox/current.zip"
php "$source/bin/cajeer" release:sign --package="$work/inbox/current.zip" --secret-key="$work/sign.key" >/dev/null
current_sha=$(sha256sum "$work/inbox/current.zip" | cut -d' ' -f1)
"${deploy[@]}" deploy "$work/inbox/current.zip" --sha256="$current_sha" --version="$target" --dry-run
http /health/ready | grep -q ready
"${deploy[@]}" deploy "$work/inbox/current.zip" --sha256="$current_sha" --version="$target"
assert_discovery_disabled
"${deploy[@]}" verify --ca /etc/cajeerengine-deploy/tls/fullchain.pem
http /api/v1/health | php -r '$j=json_decode(stream_get_contents(STDIN),true,512,JSON_THROW_ON_ERROR);exit(($j["edition_version"]===$argv[1] && $j["version"]===$argv[2])?0:1);' "$target" "$upstream"
http /api/v1/admin/dashboard -H "Authorization: Bearer $token" >/dev/null
http "/api/v1/forum/acp?view=overview" -H "Authorization: Bearer $token" >/dev/null
# Report the ACTUAL candidate installed on this physical TLS/FPM/PostgreSQL host.
# The pre-upgrade baseline report above must never be used as current evidence.
python3 "$source/tools/production-acceptance.py" --artifact "$artifact" --version "$target" \
  --ca /etc/cajeerengine-deploy/tls/fullchain.pem --domain deploy.example.invalid \
  --secrets /etc/cajeerengine-deploy/install-secrets.json --email deploy@example.invalid \
  --soak-seconds 60 --source-ip 127.0.0.1 --report "$work/production-acceptance.json"
# Subsequent negative migration/rollback targets are newer than the installed
# real release, not synthetic copies standing in for the historical hop.
old="$target"
# Use real dist dependencies and a real PostgreSQL migration for update/rollback verification.
mkdir "$work/fixture"; unzip -q "$artifact" -d "$work/fixture"
fixture="$work/fixture/cajeerengine"
new=$(php -r '$v=explode(".",$argv[1]); echo $v[0].".".$v[1].".".((int)$v[2]+1);' "$old")
python3 "$source/deploy/update_fixture.py" "$fixture" "$new" "$old"
printf 'CREATE TABLE ce_deploy_probe(id INTEGER PRIMARY KEY); INVALID SQL;\n' > "$fixture/migrations/pgsql/9999_deploy_probe.sql"
(cd "$fixture"; php tools/build-release.php --dist --target-dir="$work/broken" --json >/dev/null)
broken="$work/broken/cajeerengine-$new-dist.zip"
php "$source/bin/cajeer" release:sign --package="$broken" --secret-key="$work/sign.key" >/dev/null
broken_sha=$(sha256sum "$broken" | cut -d' ' -f1)
if "${deploy[@]}" deploy "$broken" --sha256="$broken_sha" --version="$new"; then echo 'Broken migration accepted'; exit 1; fi
# Failure at signature/preflight is not a successful migration-rollback test.
python3 - "$new" "$broken_sha" <<'PYROLLBACK'
import json, sys
from pathlib import Path
result = json.loads(Path('/srv/cajeerengine/app/storage/app/updates/last-update.json').read_text())
if not (result.get('state') == 'rolled_back' and result.get('target_version') == sys.argv[1]
        and result.get('sha256') == sys.argv[2] and result.get('backup', {}).get('id')
        and 'SQLSTATE[42601]' in result.get('error', '')):
    raise SystemExit('Broken SQL fixture did not reach migration and verified rollback')
PYROLLBACK
PGPASSWORD=DeploySmokeDbPassword_92X psql -h 127.0.0.1 -U ce_deploy_smoke -d ce_deploy_smoke -Atc "SELECT to_regclass('public.ce_deploy_probe') IS NULL" | grep -qx t
[[ $(cat /srv/cajeerengine/app/VERSION) == "$upstream" ]]
[[ $(cd /srv/cajeerengine/app && php "$work/tool/deploy/verify.php" --identity | php -r 'echo json_decode(stream_get_contents(STDIN),true)["edition_version"];') == "$old" ]]
http /health/ready | grep -q ready
# A failed update pins its signed digest. Never reuse that version for changed bytes.
new=$(php -r '$v=explode(".",$argv[1]); echo $v[0].".".$v[1].".".((int)$v[2]+1);' "$new")
python3 "$source/deploy/update_fixture.py" "$fixture" "$new" "$old"
printf 'CREATE TABLE ce_deploy_probe(id INTEGER PRIMARY KEY); INSERT INTO ce_deploy_probe VALUES (1);\n' > "$fixture/migrations/pgsql/9999_deploy_probe.sql"
(cd "$fixture"; php tools/build-release.php --dist --target-dir="$work/good" --json >/dev/null)
good="$work/good/cajeerengine-$new-dist.zip"
php "$source/bin/cajeer" release:sign --package="$good" --secret-key="$work/sign.key" >/dev/null
"${deploy[@]}" deploy "$good" --sha256="$(sha256sum "$good" | cut -d' ' -f1)" --version="$new"
"${deploy[@]}" verify --ca /etc/cajeerengine-deploy/tls/fullchain.pem
[[ $(cat /srv/cajeerengine/app/VERSION) == "$upstream" ]]
http /api/v1/health | php -r '$j=json_decode(stream_get_contents(STDIN),true,512,JSON_THROW_ON_ERROR);exit(($j["edition_version"]===$argv[1] && $j["version"]===$argv[2])?0:1);' "$new" "$upstream"
http /api/v1/admin/dashboard -H "Authorization: Bearer $token" >/dev/null
http "/api/v1/forum/acp?view=overview" -H "Authorization: Bearer $token" >/dev/null
PGPASSWORD=DeploySmokeDbPassword_92X psql -h 127.0.0.1 -U ce_deploy_smoke -d ce_deploy_smoke -Atc 'SELECT count(*) FROM ce_deploy_probe' | grep -qx 1
# Runtime sandbox must prevent writes to shipped code from the service namespace.
mainpid=$(systemctl show -p MainPID --value cajeerengine-php.service)
nsenter -t "$mainpid" -m -- runuser -u cajeerengine -g www-data -- test ! -w /srv/cajeerengine/app/core
[[ ! -e /var/lib/cajeerengine-deploy/maintenance ]]
# Publish evidence only after upgrade, rollback and service checks have also passed.
if [[ -n ${CE_CERT_REPORT:-} ]]; then
  install -m 0644 "$work/production-acceptance.json" "$CE_CERT_REPORT"
fi
echo 'Forum production host smoke passed: authentic signed upgrade, TLS, FPM, PostgreSQL, failed migration recovery and controlled rollback'
