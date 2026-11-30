#!/usr/bin/env python3
"""Exercise the actual PHP SMTP transport over a local TCP connection, without vendor."""
import email
import email.policy
import os
import socketserver
import subprocess
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Load all first-party dependencies, as the application PSR-4 autoloader does.
BOOTSTRAP = r'''
spl_autoload_register(static function (string $class): void {
    $prefix = 'CajeerEngine\\';
    if (!str_starts_with($class, $prefix)) return;
    $file = 'core/' . str_replace('\\', '/', substr($class, strlen($prefix))) . '.php';
    if (is_file($file)) require $file;
});
'''


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        self.wfile.write(b'220 localhost ESMTP test\r\n')
        while True:
            line = self.rfile.readline(4096)
            if not line:
                return
            if line.startswith(b'EHLO '):
                self.wfile.write(b'250-localhost\r\n250 SIZE 1000000\r\n')
            elif line.startswith((b'MAIL FROM:', b'RCPT TO:')):
                self.wfile.write(b'250 OK\r\n')
            elif line == b'DATA\r\n':
                self.wfile.write(b'354 send message\r\n')
                lines = []
                while True:
                    line = self.rfile.readline(4096)
                    if line == b'.\r\n':
                        break
                    if not line:
                        return
                    lines.append(line)
                if self.server.reject:
                    self.wfile.write(b'451 temporary failure\r\n')
                else:
                    self.server.messages.append(email.message_from_bytes(b''.join(lines), policy=email.policy.default))
                    self.wfile.write(b'250 accepted\r\n')
            elif line.startswith(b'AUTH '):
                # Record only that credentials were sent, never their contents.
                self.server.auth_attempts += 1
                self.wfile.write(b'535 authentication forbidden\r\n')
            elif line == b'QUIT\r\n':
                self.wfile.write(b'221 goodbye\r\n')
                return
            else:
                self.wfile.write(b'500 unexpected\r\n')


class Server(socketserver.TCPServer):
    allow_reuse_address = True


def run(code, env):
    return subprocess.run(['php', '-r', BOOTSTRAP + code], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=15)


def success(code, env):
    result = run(code, env)
    assert result.returncode == 0, f'PHP SMTP failed ({result.returncode}): {result.stderr}'


def failure(code, env, reason):
    result = run(code, env)
    assert result.returncode != 0, f'Expected SMTP rejection: {reason}'
    assert f'RuntimeException: {reason} in ' in result.stderr, result.stderr


def main():
    with Server(('127.0.0.1', 0), Handler) as server, tempfile.TemporaryDirectory() as work:
        server.messages = []
        server.reject = False
        server.auth_attempts = 0
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            env = os.environ.copy()
            # Never inherit an operator-mounted secret from the invoking environment.
            env.pop('FORUM_SMTP_PASSWORD_FILE', None)
            env.update(APP_URL='http://127.0.0.1:8080', FORUM_SMTP_HOST='127.0.0.1',
                       FORUM_SMTP_PORT=str(server.server_address[1]), FORUM_SMTP_SECURITY='plain',
                       FORUM_SMTP_FROM='forum@example.test', FORUM_SMTP_USERNAME='', FORUM_SMTP_PASSWORD='')
            code = r'$m=new CajeerEngine\Forum\Security\IdentityMail();$m->deliver("user@example.test","Forum subscription digest","Two subscription updates\r\nhttps://example.test/forum/watches\r\n","forum-test-123");'
            success(code, env)
            msg = server.messages[0]
            assert msg['To'] == 'user@example.test' and msg['Message-ID'] == '<forum-test-123@localhost>'
            assert 'Two subscription updates' in msg.get_content() and 'https://example.test/forum/watches' in msg.get_content()
            server.reject = True
            failure(code, env, 'SMTP command failed')
            assert len(server.messages) == 1
            server.reject = False
            success(code, env)
            assert len(server.messages) == 2 and server.messages[1]['Message-ID'] == msg['Message-ID']
            failure(code, env | {'FORUM_SMTP_USERNAME': 'test', 'FORUM_SMTP_PASSWORD': 'fixture-secret'},
                    'SMTP authentication requires TLS')
            secret = Path(work) / 'smtp-password'
            secret.write_text('fixture-secret\n', encoding='utf-8')
            secret.chmod(0o600)
            file_env = env | {'FORUM_SMTP_USERNAME': 'test', 'FORUM_SMTP_PASSWORD_FILE': str(secret)}
            failure(code, file_env, 'SMTP authentication requires TLS')
            failure(code, file_env | {'FORUM_SMTP_PASSWORD': 'conflicting-fixture'},
                    'Conflicting secret sources: FORUM_SMTP_PASSWORD')
            secret.chmod(0o666)
            failure(code, file_env, 'Unsafe secret file: FORUM_SMTP_PASSWORD')
            assert server.auth_attempts == 0 and len(server.messages) == 2
            verify = r'(new CajeerEngine\Forum\Security\IdentityMail())->send("user@example.test","verify",str_repeat("a",64));'
            success(verify, env)
            assert len(server.messages) == 3 and '/forum/verify-email#token=' in server.messages[-1].get_content()
        finally:
            server.shutdown()
            worker.join(timeout=5)
    print('PASS live PHP SMTP MIME delivery, stable Message-ID, temporary failure, plaintext auth rejection, secret-file policy, identity mail compatibility')


if __name__ == '__main__':
    main()
