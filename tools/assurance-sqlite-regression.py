#!/usr/bin/env python3
"""Real SQLite migration, per-session assurance and transaction rollback checks."""
from pathlib import Path
import sqlite3
import time

root = Path(__file__).resolve().parents[1]
db = sqlite3.connect(':memory:')
db.execute('PRAGMA foreign_keys=ON')
db.executescript('CREATE TABLE ce_users (id TEXT PRIMARY KEY); CREATE TABLE ce_api_tokens (id TEXT PRIMARY KEY,user_id TEXT,name TEXT,revoked_at TEXT,expires_at TEXT);')
for fn in ['0063_engine_unified_sessions.sql', '0064_engine_oidc_global_logout.sql']:
    db.executescript((root / 'migrations/sqlite' / fn).read_text())
uid = '11111111-1111-4111-8111-111111111111'
uid2 = '22222222-2222-4222-8222-222222222222'
db.executemany('INSERT INTO ce_users(id) VALUES (?)', [(uid,), (uid2,)])
for sid, who, provider in [('local', uid, 'local'), ('sso', uid, 'skif4er'), ('other', uid2, 'local'), ('expired', uid, 'local'), ('revoked', uid, 'local')]:
    db.execute('INSERT INTO ce_api_tokens (id,user_id,name) VALUES (?, ?, ?)', (sid, who, 'admin-session'))
    db.execute('INSERT INTO ce_user_sessions (token_id,user_id,provider) VALUES (?,?,?)', (sid, who, provider))
db.commit()
# Apply the actual assurance migration to a populated session registry.
db.executescript((root / 'migrations/sqlite/0065_engine_authentication_assurance.sql').read_text())
cols = {r[1] for r in db.execute('PRAGMA table_info(ce_user_sessions)')}
assert {'assured_at', 'assurance_mfa', 'assurance_method'} <= cols
assert db.execute('SELECT COUNT(*) FROM ce_user_sessions WHERE assured_at IS NULL AND assurance_method IS NULL AND assurance_mfa=0').fetchone()[0] == 5
print('PASS 0065 upgrades populated SQLite session registry without granting assurance')
now = int(time.time())
# Mirror AuthenticationAssurance::stamp, including session ownership, token expiry,
# and provider restriction. Local password proof cannot elevate an OIDC session.
query = """UPDATE ce_user_sessions SET assured_at = ?, assurance_method = ?, assurance_mfa = ?
WHERE token_id = ? AND user_id = ? AND revoked_at IS NULL
AND EXISTS (SELECT 1 FROM ce_api_tokens t WHERE t.id = ce_user_sessions.token_id AND t.user_id = ?
AND t.name = 'admin-session' AND t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at > CURRENT_TIMESTAMP))"""
local_query = query + " AND provider IN ('local','legacy')"
oidc_query = query + ' AND provider = ?'
assert db.execute(local_query, (now, 'local', 0, 'other', uid, uid)).rowcount == 0
assert db.execute(local_query, (now, 'local', 0, 'local', uid, uid)).rowcount == 1
assert db.execute('SELECT assured_at FROM ce_user_sessions WHERE token_id=?', ('other',)).fetchone()[0] is None
print('PASS assurance cannot be stamped on another user session')
assert db.execute(local_query, (now, 'local', 1, 'sso', uid, uid)).rowcount == 0
print('PASS local password cannot elevate OIDC session')
db.execute("UPDATE ce_api_tokens SET expires_at = '2000-01-01 00:00:00' WHERE id = 'expired'")
assert db.execute(local_query, (now, 'local', 0, 'expired', uid, uid)).rowcount == 0
print('PASS expired token cannot renew assurance')
db.execute("UPDATE ce_user_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE token_id = 'revoked'")
assert db.execute(local_query, (now, 'local', 0, 'revoked', uid, uid)).rowcount == 0
print('PASS revoked session cannot renew assurance')
db.execute("UPDATE ce_api_tokens SET revoked_at = CURRENT_TIMESTAMP WHERE id = 'local'")
assert db.execute(local_query, (now, 'local', 1, 'local', uid, uid)).rowcount == 0
print('PASS revoked token cannot renew assurance')
db.commit()
db.execute('BEGIN')
assert db.execute(oidc_query, (now, 'oidc', 1, 'sso', uid, uid, 'skif4er')).rowcount == 1
db.rollback()
assert db.execute('SELECT assured_at FROM ce_user_sessions WHERE token_id=?', ('sso',)).fetchone()[0] is None
print('PASS failed transaction leaves no assurance evidence')
assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
assert db.execute('PRAGMA foreign_key_check').fetchall() == []
print('PASS SQLite integrity and foreign keys')
